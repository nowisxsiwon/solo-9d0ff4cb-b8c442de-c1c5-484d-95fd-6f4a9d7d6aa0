"""缩图 CPU 用时校准的单元测试。

覆盖：

* 内置样图与纯标准库缩放（面积平均、等尺寸、目标尺寸校验）；
* 校准批次：逐张测量、合计毫秒、一次只校准一批、取消；
* 仿真插队：已受理仿真排到尚未开测样图前，已测有效样本保留；
* 重叠作废重测：测量窗口与仿真窗口重叠（含仿真报错）即重测；
* 校准失败保留上次成功值，回填取上次成功值；
* Flask 路由：start/status/cancel/apply/samples 与 simulate 插队联动。

测量函数用可注入的假实现，使时序与重叠场景完全确定、可重复。
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import calibration as calibration_mod  # noqa: E402
from app.calibration import CalibrationError, CalibrationManager  # noqa: E402
from app.samples import (  # noqa: E402
    SampleImage,
    build_samples,
    measure_resize_cpu,
    resize_area,
)

try:
    import flask  # noqa: F401
    HAS_FLASK = True
except ImportError:
    HAS_FLASK = False


# ---------------------------------------------------------------------------
# 测试夹具：可编排的假测量函数 + 假样图
# ---------------------------------------------------------------------------

def make_fake_samples(n: int = 4) -> list[SampleImage]:
    samples = []
    for i in range(n):
        w = h = 8
        px = bytes([(i * 7 + k) & 0xFF for k in range(w * h * 4)])
        samples.append(SampleImage(f"sample-{i + 1}", w, h, px, seed=i + 1))
    return samples


class ScriptedMeasure:
    """按样图 id 返回确定 cpu_ms 的假测量；重测同一样图给同一值，不抽干队列。

    ``values`` 为 {sample_id: cpu_ms}；``on_call`` 可在测量线程内触发仿真
    登记等动作，用于构造“测量进行中来了仿真”的重叠场景。
    """

    def __init__(self, values, on_call=None, delay=0.0):
        self.values = dict(values)
        self.on_call = on_call
        self.delay = delay
        self.calls = 0
        self.per_sample_calls = {}
        self.lock = threading.Lock()

    def __call__(self, image):
        with self.lock:
            self.calls += 1
            self.per_sample_calls[image.id] = \
                self.per_sample_calls.get(image.id, 0) + 1
        if self.delay:
            time.sleep(self.delay)
        if self.on_call is not None:
            self.on_call(image)
        cpu = self.values.get(image.id, 5)
        return cpu, 1


class FailingThenValueMeasure:
    """第一张样图前 ``fail_times`` 次抛错/给 0，之后恢复正常值。"""

    def __init__(self, fail_times, values, *, error=False):
        self.fail_times = fail_times
        self.values = values
        self.error = error
        self.attempts = {}

    def __call__(self, image):
        n = self.attempts.get(image.id, 0) + 1
        self.attempts[image.id] = n
        if image.id == "sample-1" and n <= self.fail_times:
            if self.error:
                raise RuntimeError("缩放炸了")
            return 0, 1
        return self.values.get(image.id, 5), 1


class WaitGate:
    """测量函数阻塞点，用于精确控制“正在测第一张时仿真到达”。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, image):
        self.entered.set()
        self.release.wait(timeout=5)


def sample_values(*vals):
    """构造 {sample-1: vals[0], ...} 形式的确定性取值表。"""
    return {f"sample-{i + 1}": v for i, v in enumerate(vals)}


# ---------------------------------------------------------------------------
# 样图与缩放
# ---------------------------------------------------------------------------

class SamplesTests(unittest.TestCase):
    def test_build_samples_deterministic(self):
        a = build_samples()
        b = build_samples()
        self.assertEqual(len(a), 8)
        self.assertEqual([s.id for s in a], [f"sample-{i}" for i in range(1, 9)])
        for x, y in zip(a, b):
            self.assertEqual(x.pixels, y.pixels)
            self.assertEqual((x.width, x.height), (y.width, y.height))

    def test_resize_area_averages(self):
        # 2x2 -> 1x1：四像素各通道取整平均。
        img = SampleImage("t", 2, 2, bytes([
            0, 0, 0, 255,
            10, 10, 10, 255,
            20, 20, 20, 255,
            30, 30, 30, 255,
        ]), seed=1)
        out = resize_area(img, 1, 1)
        self.assertEqual(list(out), [15, 15, 15, 255])

    def test_resize_equal_size_returns_pixels(self):
        img = make_fake_samples(1)[0]
        self.assertEqual(resize_area(img, img.width, img.height), img.pixels)

    def test_resize_rejects_nonpositive_target(self):
        img = make_fake_samples(1)[0]
        with self.assertRaises(ValueError):
            resize_area(img, 0, 4)

    def test_measure_returns_positive_cpu_for_real_sample(self):
        img = build_samples()[0]
        cpu_ms, wall_ms = measure_resize_cpu(img)
        self.assertGreaterEqual(cpu_ms, 1)
        self.assertGreaterEqual(wall_ms, 0)


# ---------------------------------------------------------------------------
# 校准批次基础流程
# ---------------------------------------------------------------------------

class CalibrationBasicTests(unittest.TestCase):
    def setUp(self):
        self.mgr = CalibrationManager(
            measure_fn=ScriptedMeasure(sample_values(5, 7, 6, 8)),
            sample_builder=lambda: make_fake_samples(4),
        )

    def _wait_done(self, mgr=None, timeout=2.0):
        mgr = mgr or self.mgr
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = mgr.get_status()
            if st["batch"]["status"] != "running":
                return st
            time.sleep(0.01)
        self.fail("校准批次未在超时内结束")

    def test_full_batch_aggregates_total_ms(self):
        st = self.mgr.start(4)
        self.assertTrue(st["running"])
        final = self._wait_done()
        self.assertEqual(final["batch"]["status"], "done")
        self.assertEqual(final["batch"]["total_cpu_ms"], 26)  # 5+7+6+8
        self.assertTrue(all(it["state"] == "valid"
                            for it in final["batch"]["samples"]))
        last = self.mgr.get_last_success()
        self.assertEqual(last["total_cpu_ms"], 26)
        self.assertEqual(self.mgr.last_success_total_ms(), 26)

    def test_only_one_batch_at_a_time(self):
        self.mgr.start(3)
        with self.assertRaises(CalibrationError):
            self.mgr.start(2)
        self._wait_done()
        # 结束后允许新批次
        self.mgr.start(1)
        self._wait_done()

    def test_count_validation(self):
        for bad in (0, -1, 9, 100):
            with self.assertRaises(CalibrationError):
                self.mgr.start(bad)

    def test_cancel_between_samples_keeps_valid_ones(self):
        gate = WaitGate()
        mgr = CalibrationManager(
            measure_fn=ScriptedMeasure(sample_values(5, 7, 6, 8), on_call=gate),
            sample_builder=lambda: make_fake_samples(4),
        )
        mgr.start(4)
        self.assertTrue(gate.entered.wait(timeout=2))  # 第一张测量中
        mgr.cancel()
        gate.release.set()
        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "cancelled")

    def test_zero_cpu_retried_then_succeeds(self):
        # 第一次测到 0（测不准），第二次给正常值。
        mgr = CalibrationManager(
            measure_fn=FailingThenValueMeasure(
                1, sample_values(9), error=False),
            sample_builder=lambda: make_fake_samples(1),
        )
        mgr.start(1)
        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "done")
        self.assertEqual(final["batch"]["total_cpu_ms"], 9)
        item = final["batch"]["samples"][0]
        self.assertEqual(item["attempts"], 2)
        self.assertEqual(item["state"], "valid")


# ---------------------------------------------------------------------------
# 仿真插队与重叠作废重测
# ---------------------------------------------------------------------------

class SimulationInterleaveTests(unittest.TestCase):
    def _wait_done(self, mgr, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = mgr.get_status()
            if st["batch"]["status"] != "running":
                return st
            time.sleep(0.01)
        self.fail("校准批次未在超时内结束")

    def test_simulation_jumps_ahead_of_unstarted_samples(self):
        """已受理仿真排在尚未开始测的样图前：第 1 张测完后仿真先跑完，
        之后才测第 2..4 张。

        门卡在 worker“两张样图之间”的等待点（patched_wait），不在测量函数
        内部，因此没有任何测量窗口横跨仿真，每张只测一次、不触发重测。
        """
        events = []
        sample1_finished = threading.Event()
        reached_gap = threading.Event()     # worker 已到 sample-1/2 之间的等待点
        release_gap = threading.Event()

        def measure(image):
            events.append(("measure-start", image.id))
            time.sleep(0.01)  # 让测量窗口在 monotonic 轴上可分辨
            if image.id == "sample-1":
                sample1_finished.set()
            return 4, 10

        mgr = CalibrationManager(
            measure_fn=measure, sample_builder=lambda: make_fake_samples(4)
        )
        original_wait = mgr._wait_until_simulation_idle

        def patched_wait(batch_id):
            # 只在 sample-1 已完成、即将开测 sample-2 的那个间隔阻塞；
            # sample-1 之前的首次等待直接放行。
            if sample1_finished.is_set() and not reached_gap.is_set():
                reached_gap.set()
                release_gap.wait(timeout=5)
            return original_wait(batch_id)

        mgr._wait_until_simulation_idle = patched_wait

        def run_sim():
            sample1_finished.wait(timeout=2)
            reached_gap.wait(timeout=2)
            mgr.begin_simulation()
            sim_start = time.monotonic()
            events.append(("sim", "begin"))
            time.sleep(0.03)
            events.append(("sim", "end"))
            mgr.end_simulation(sim_start, time.monotonic(), ok=True)
            release_gap.set()  # 仿真结束，worker 才可以开测 sample-2

        sim_thread = threading.Thread(target=run_sim)
        sim_thread.start()
        mgr.start(4)
        sim_thread.join()
        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "done")
        # 没有测量窗口横跨仿真：每张只测一次。
        self.assertTrue(all(it["attempts"] == 1
                            for it in final["batch"]["samples"]))

        sim_end_pos = max(i for i, e in enumerate(events)
                          if e == ("sim", "end"))
        before_sim = [e[1] for e in events[:sim_end_pos + 1]
                      if e[0] == "measure-start"]
        after_sim = [e[1] for e in events[sim_end_pos + 1:]
                     if e[0] == "measure-start"]
        self.assertEqual(before_sim, ["sample-1"])
        self.assertEqual(after_sim, ["sample-2", "sample-3", "sample-4"])

    def test_overlapping_simulation_invalidates_and_retests_sample(self):
        """测量进行中来了仿真（窗口重叠）：该样本作废重测，其余有效样本保留。"""
        gate = WaitGate()
        values = sample_values(5, 7, 8, 9)
        measure = ScriptedMeasure(values, on_call=gate)

        mgr = CalibrationManager(
            measure_fn=measure, sample_builder=lambda: make_fake_samples(4)
        )
        mgr.start(4)
        self.assertTrue(gate.entered.wait(timeout=2))

        # 第一张测量被 gate 挡住期间，插入一个与其重叠的仿真。
        mgr.begin_simulation()
        sim_start = time.monotonic()
        time.sleep(0.01)
        sim_end = time.monotonic()
        mgr.end_simulation(sim_start, sim_end, ok=True)
        gate.release.set()

        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "done")
        first = final["batch"]["samples"][0]
        self.assertEqual(first["state"], "valid")       # 重测后有效
        self.assertEqual(first["attempts"], 2)          # 首测作废 + 重测
        # 其余样图只测一次，有效样本接着用。
        for it in final["batch"]["samples"][1:]:
            self.assertEqual(it["state"], "valid")
            self.assertEqual(it["attempts"], 1)
        # 合计 = 重测的 5 + 7 + 8 + 9
        self.assertEqual(final["batch"]["total_cpu_ms"], 29)

    def test_failed_simulation_also_invalidates_overlapping_sample(self):
        gate = WaitGate()
        measure = ScriptedMeasure(sample_values(6, 9), on_call=gate)
        mgr = CalibrationManager(
            measure_fn=measure, sample_builder=lambda: make_fake_samples(2)
        )
        mgr.start(2)
        self.assertTrue(gate.entered.wait(timeout=2))
        mgr.begin_simulation()
        s = time.monotonic()
        time.sleep(0.01)
        mgr.end_simulation(s, time.monotonic(), ok=False)  # 仿真报错
        gate.release.set()
        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "done")
        self.assertEqual(final["batch"]["samples"][0]["attempts"], 2)

    def test_non_overlapping_simulation_keeps_samples(self):
        """仿真窗口与所有测量窗口不相交：样本不作废，各测一次。"""
        mgr = CalibrationManager(
            measure_fn=ScriptedMeasure(sample_values(5, 6)),
            sample_builder=lambda: make_fake_samples(2),
        )
        # 校准开始前就结束的仿真（窗口在过去），不可能与后续测量重叠。
        past = time.monotonic() - 10
        mgr.begin_simulation()
        mgr.end_simulation(past, past + 0.01, ok=True)
        mgr.start(2)
        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "done")
        self.assertTrue(all(it["attempts"] == 1
                            for it in final["batch"]["samples"]))

    def test_failure_keeps_last_success_value(self):
        # 先成功一批
        mgr = CalibrationManager(
            measure_fn=ScriptedMeasure(sample_values(10, 20)),
            sample_builder=lambda: make_fake_samples(2),
        )
        mgr.start(2)
        self._wait_done(mgr)
        self.assertEqual(mgr.last_success_total_ms(), 30)

        # 第二批持续抛错，超过单样本尝试上限 -> 整批失败
        def boom(image):
            raise RuntimeError("缩放炸了")

        # 复用同一个 last_success：通过替换其测量函数模拟“同一服务”的后续批次。
        mgr._measure_fn = boom
        mgr.start(1)
        final = self._wait_done(mgr)
        self.assertEqual(final["batch"]["status"], "failed")
        self.assertIn("缩放炸了", final["batch"]["error"])
        # 上次成功值保留，回填仍可用
        self.assertEqual(mgr.last_success_total_ms(), 30)

    def test_apply_without_success_raises(self):
        mgr = CalibrationManager(
            measure_fn=ScriptedMeasure(sample_values(1)),
            sample_builder=lambda: make_fake_samples(1),
        )
        with self.assertRaises(CalibrationError):
            mgr.last_success_total_ms()


# ---------------------------------------------------------------------------
# Flask 路由
# ---------------------------------------------------------------------------

@unittest.skipUnless(HAS_FLASK, "未安装 Flask，跳过 HTTP 用例")
class CalibrationApiTests(unittest.TestCase):
    def setUp(self):
        from app.web import create_app
        app = create_app()
        self.client = app.test_client()
        # 每个用例用全新的管理器状态，避免单例串扰。
        from app.web import calibration_manager as cm
        self.cm = cm
        with cm._lock:
            cm._batch = None
            cm._active_simulations = 0
            cm._sim_windows = []
            cm._last_success = None
        cm._measure_fn = ScriptedMeasure(sample_values(5, 7, 9, 11))
        cm._sample_builder = lambda: make_fake_samples(4)
        cm._samples = make_fake_samples(4)

    def _wait_batch_done(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.client.get("/api/calibration").get_json()
            if st["batch"]["status"] != "running":
                return st
            time.sleep(0.01)
        self.fail("批次未结束")

    def test_samples_endpoint(self):
        resp = self.client.get("/api/calibration/samples")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["available"], 4)
        self.assertEqual(len(data["samples"]), 4)

    def test_start_status_apply_flow(self):
        resp = self.client.post("/api/calibration/start",
                                json={"sample_count": 3})
        self.assertEqual(resp.status_code, 202)
        self.assertTrue(resp.get_json()["running"])

        final = self._wait_batch_done()
        self.assertEqual(final["batch"]["status"], "done")
        self.assertEqual(final["batch"]["total_cpu_ms"], 21)  # 5+7+9

        apply = self.client.post("/api/calibration/apply",
                                 json={"task_id": "th-2"})
        self.assertEqual(apply.status_code, 200)
        body = apply.get_json()
        self.assertEqual(body["cpu_ms"], 21)
        self.assertEqual(body["task_id"], "th-2")

    def test_start_rejects_bad_count_and_concurrent(self):
        bad = self.client.post("/api/calibration/start",
                               json={"sample_count": 0})
        self.assertEqual(bad.status_code, 400)
        too_many = self.client.post("/api/calibration/start",
                                    json={"sample_count": 99})
        self.assertEqual(too_many.status_code, 400)

        self.client.post("/api/calibration/start", json={"sample_count": 2})
        conflict = self.client.post("/api/calibration/start",
                                    json={"sample_count": 1})
        self.assertEqual(conflict.status_code, 409)
        self._wait_batch_done()

    def test_apply_without_success_returns_409(self):
        resp = self.client.post("/api/calibration/apply",
                                json={"task_id": "th-1"})
        self.assertEqual(resp.status_code, 409)

    def test_cancel_flow(self):
        gate = WaitGate()
        self.cm._measure_fn = ScriptedMeasure(
            sample_values(5, 7), on_call=gate)
        self.client.post("/api/calibration/start", json={"sample_count": 2})
        self.assertTrue(gate.entered.wait(timeout=2))
        cancelled = self.client.post("/api/calibration/cancel")
        self.assertEqual(cancelled.status_code, 200)
        gate.release.set()
        final = self._wait_batch_done()
        self.assertEqual(final["batch"]["status"], "cancelled")

    def test_simulate_interleaves_with_calibration(self):
        """真实 HTTP 仿真与校准并发：仿真经 begin/end 登记，校准最终成功，
        且 /api/simulate 本身返回 200。用小延时让窗口可分辨、避免测不准。"""
        class TimedMeasure:
            def __call__(self, image):
                time.sleep(0.02)
                return 5 if image.id == "sample-1" else 8, 20

        self.cm._measure_fn = TimedMeasure()
        self.client.post("/api/calibration/start", json={"sample_count": 2})
        from app.scenario import default_payload
        sim = self.client.post("/api/simulate", json=default_payload())
        self.assertEqual(sim.status_code, 200)
        final = self._wait_batch_done()
        self.assertEqual(final["batch"]["status"], "done")
        # 若有样本因重叠重测，attempts 会 >1；无论是否重测，合计按有效样本计。
        self.assertEqual(final["batch"]["total_cpu_ms"], 13)

    def test_failed_simulate_still_registered(self):
        # 非法仿真（quota>period）返回 400，但窗口仍登记，不破坏校准流程。
        self.cm._measure_fn = ScriptedMeasure(sample_values(5))
        self.client.post("/api/calibration/start", json={"sample_count": 1})
        bad = self.client.post("/api/simulate", json={
            "tasks": [{"id": "p", "type": "preview", "arrive_ms": 0,
                       "cpu_ms": 10, "deadline_ms": 5}],
            "profiles": [{"id": "A", "period_ms": 100, "quota_ms": 200,
                          "policy": "batch_first"}],
        })
        self.assertEqual(bad.status_code, 400)
        final = self._wait_batch_done()
        self.assertEqual(final["batch"]["status"], "done")

    def test_failed_batch_keeps_last_success_over_http(self):
        # 先成功一批（2 张，5+7=12）。
        self.cm._measure_fn = ScriptedMeasure(sample_values(5, 7))
        self.client.post("/api/calibration/start", json={"sample_count": 2})
        self._wait_batch_done()
        ok_apply = self.client.post("/api/calibration/apply",
                                    json={"task_id": "th-1"})
        self.assertEqual(ok_apply.get_json()["cpu_ms"], 12)

        # 后续批次持续抛错 -> 整批失败。
        def boom(image):
            raise RuntimeError("缩放炸了")
        self.cm._measure_fn = boom
        fail_resp = self.client.post("/api/calibration/start",
                                     json={"sample_count": 1})
        self.assertEqual(fail_resp.status_code, 202)
        final = self._wait_batch_done()
        self.assertEqual(final["batch"]["status"], "failed")
        self.assertIn("缩放炸了", final["batch"]["error"])

        # 上次成功值保留：回填仍返回 12，并带来源批次。
        apply = self.client.post("/api/calibration/apply",
                                 json={"task_id": "th-1"})
        self.assertEqual(apply.status_code, 200)
        body = apply.get_json()
        self.assertEqual(body["cpu_ms"], 12)
        self.assertIsNotNone(body["source_batch_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
