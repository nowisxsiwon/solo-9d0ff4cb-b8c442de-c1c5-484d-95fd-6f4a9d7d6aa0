"""缩图 CPU 用时校准：后台逐张测量 + 与仿真请求的互让与作废重测。

设计要点（与试跑页需求逐条对应）：

* **服务一次只校准一批**：模块内单例 ``calibration_manager`` 持有至多一个
  running 批次；批次进行中再次发起会被拒绝（``CalibrationError``）。
* **逐张测缩放阶段的进程 CPU 用时**：后台守护线程对每张内置样图调用
  ``samples.measure_resize_cpu``，取 ``time.process_time`` 口径的整数毫秒。
* **仿真不整批等待，已受理的仿真排在尚未开始测的样图前**：
  - 请求线程调用 :meth:`begin_simulation` 登记仿真并置位“有仿真待跑”；
  - 后台线程在**两张样图之间**检查到待跑/在跑仿真就停手等待，等仿真
    :meth:`end_simulation` 结束后才继续下一张，从而把仿真排到所有
    “尚未开始测”的样图前面；正在测的那一张不会被中途打断。
* **样本与仿真执行时段重叠就重测，仿真报错也一样**：测量窗口（monotonic
  区间）与任一仿真窗口相交的样本标记为 ``invalidated`` 并重新测量；
  仿真无论成功还是抛错都登记窗口（``end_simulation(ok=False)``），
  因此报错的仿真同样会触发重测。
* **已测好的有效样本接着用**：只有重叠的那一张作废，其余有效样本保留，
  凑齐所选张数即完成；``last_success`` 保存上次成功批次，本批失败时
  页面回填仍取上次成功值。
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Optional

from .samples import SampleImage, build_samples, measure_resize_cpu

# 单张样图最多尝试次数（含首次测量）：正常 1 次即成功；只有持续被仿真
# 打断才会重测，超过上限判整批失败，避免后台线程无限重试。
MAX_ATTEMPTS_PER_SAMPLE = 8
# 后台线程在两张样图之间等待仿真结束的单次休眠上限（秒），用条件变量唤醒。
IDLE_WAIT_TIMEOUT = 0.5
# 仿真窗口只保留最近这么多条用于重叠判断，避免长跑进程里列表无限增长。
MAX_SIM_WINDOWS = 200


class CalibrationError(RuntimeError):
    """校准操作不合法（如已有批次在跑、参数越界、没有可用成功值）。"""


def _intervals_overlap(a_start: float, a_end: float,
                       b_start: float, b_end: float) -> bool:
    """两个单调时钟半开区间是否相交（端点恰好相接不算重叠）。"""
    return a_start < b_end and b_start < a_end


class CalibrationManager:
    """线程安全的校准批次管理器（进程内单例，单 worker 部署下即服务单例）。"""

    def __init__(self,
                 measure_fn: Callable[[SampleImage], tuple[int, int]]
                 = measure_resize_cpu,
                 sample_builder: Callable[[], list[SampleImage]]
                 = build_samples) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._measure_fn = measure_fn
        self._sample_builder = sample_builder
        self._samples: list[SampleImage] = sample_builder()

        # 当前批次状态；None 表示空闲。
        self._batch: Optional[dict[str, Any]] = None
        # 已受理、尚未跑完的仿真数量；>0 时后台线程不开新样图。
        self._active_simulations = 0
        # 全部仿真的执行窗口（monotonic 起止 + 是否成功），用于重叠判断。
        self._sim_windows: list[dict[str, float | bool]] = []
        # 上次成功批次的结果（进程内保留；服务重启后清空）。
        self._last_success: Optional[dict[str, Any]] = None

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------

    @property
    def sample_count(self) -> int:
        return len(self._samples)

    def sample_metas(self) -> list[dict[str, Any]]:
        return [s.to_meta() for s in self._samples]

    def is_running(self) -> bool:
        with self._lock:
            return self._batch is not None and self._batch["status"] == "running"

    def get_last_success(self) -> Optional[dict[str, Any]]:
        with self._lock:
            return dict(self._last_success) if self._last_success else None

    def get_status(self) -> dict[str, Any]:
        """给前端轮询用的完整状态快照。"""
        with self._lock:
            batch = None
            if self._batch is not None:
                batch = {
                    "batch_id": self._batch["batch_id"],
                    "status": self._batch["status"],
                    "requested_count": self._batch["requested_count"],
                    "total_cpu_ms": self._batch["total_cpu_ms"],
                    "error": self._batch["error"],
                    "started_at_ms": self._batch["started_at_ms"],
                    "finished_at_ms": self._batch.get("finished_at_ms"),
                    "samples": [
                        {k: v for k, v in item.items()
                         if k not in ("wall_start", "wall_end")}
                        for item in self._batch["samples"]
                    ],
                }
            return {
                "running": self.is_running(),
                "available_samples": len(self._samples),
                "batch": batch,
                "last_success": (dict(self._last_success)
                                 if self._last_success else None),
            }

    # ------------------------------------------------------------------
    # 批次生命周期
    # ------------------------------------------------------------------

    def start(self, requested_count: int) -> dict[str, Any]:
        """发起一批校准；后台线程逐张测量，立即返回批次初始状态。"""
        if not isinstance(requested_count, int) or isinstance(requested_count, bool):
            raise CalibrationError("校准张数必须是整数")
        if requested_count < 1:
            raise CalibrationError("校准张数至少 1 张")
        if requested_count > len(self._samples):
            raise CalibrationError(
                f"校准张数不能超过内置样图数量 {len(self._samples)}"
                f"（当前请求 {requested_count}）"
            )
        with self._lock:
            if self._batch is not None and self._batch["status"] == "running":
                raise CalibrationError(
                    "已有一批校准正在进行，服务一次只校准一批；请等待其结束或取消"
                )
            batch_id = f"cal-{uuid.uuid4().hex[:12]}"
            now_wall = time.monotonic()
            self._batch = {
                "batch_id": batch_id,
                "status": "running",          # running | done | failed | cancelled
                "requested_count": requested_count,
                "total_cpu_ms": 0,
                "error": None,
                "started_at_ms": round(now_wall * 1000),
                "finished_at_ms": None,
                "cancel": False,
                "samples": [
                    {
                        "sample_id": self._samples[i].id,
                        "index": i,
                        "state": "pending",   # pending | measuring | valid | invalidated | failed
                        "attempts": 0,
                        "cpu_ms": None,
                        "wall_start": None,    # 内部 monotonic 秒，不直接对外
                        "wall_end": None,
                        "wall_start_ms": None,
                        "wall_end_ms": None,
                        "invalidated_by_simulation": False,
                        "last_error": None,
                    }
                    for i in range(requested_count)
                ],
            }
            thread = threading.Thread(
                target=self._run_batch,
                name=f"calibration-{batch_id}",
                args=(batch_id,),
                daemon=True,
            )
            thread.start()
            return self.get_status()

    def cancel(self) -> dict[str, Any]:
        """请求取消当前批次：已测有效样本保留，整批标记为 cancelled。"""
        with self._lock:
            if self._batch is None or self._batch["status"] != "running":
                raise CalibrationError("当前没有正在进行的校准批次")
            self._batch["cancel"] = True
            self._cond.notify_all()
            return self.get_status()

    # ------------------------------------------------------------------
    # 仿真请求的插队登记（由 /api/simulate 路由包裹调用）
    # ------------------------------------------------------------------

    def begin_simulation(self) -> None:
        """登记一个已受理、即将执行的仿真请求。"""
        with self._lock:
            self._active_simulations += 1
            # 唤醒可能在等待“仿真跑完”的后台线程——这里是反过来通知它
            # 仿真已开始；后台线程只在两张样图之间检查 active 计数。
            self._cond.notify_all()

    def end_simulation(self, wall_start: float, wall_end: float,
                       ok: bool) -> None:
        """登记仿真执行窗口并结束一个仿真计数。

        窗口会立刻作废所有与之重叠的在测/已测样本；``ok=False``（仿真
        校验失败或引擎报错）同样登记，因此报错仿真也会触发重测。
        """
        with self._lock:
            self._sim_windows.append({
                "start": wall_start,
                "end": max(wall_end, wall_start),
                "ok": ok,
            })
            if len(self._sim_windows) > MAX_SIM_WINDOWS:
                del self._sim_windows[:-MAX_SIM_WINDOWS]
            self._active_simulations = max(0, self._active_simulations - 1)
            self._invalidate_overlapped_locked(wall_start, wall_end)
            self._cond.notify_all()

    # ------------------------------------------------------------------
    # 回填
    # ------------------------------------------------------------------

    def last_success_total_ms(self) -> int:
        """返回上次成功校准的合计 CPU 毫秒；没有成功值时抛错。"""
        with self._lock:
            if self._last_success is None:
                raise CalibrationError(
                    "还没有成功的校准结果，请先完成一批校准后再回填"
                )
            return int(self._last_success["total_cpu_ms"])

    # ------------------------------------------------------------------
    # 后台工作线程
    # ------------------------------------------------------------------

    def _run_batch(self, batch_id: str) -> None:
        try:
            with self._lock:
                batch = self._batch
                requested = batch["requested_count"]

            for index in range(requested):
                if not self._wait_until_simulation_idle(batch_id):
                    return  # 被取消
                self._measure_one_with_retries(batch_id, index)
                if self._batch is None or self._batch["batch_id"] != batch_id:
                    return
                if self._batch["status"] != "running":
                    return

            self._complete_batch(batch_id)
        except Exception as exc:  # noqa: BLE001 - 任何意外都要落到批次状态
            with self._lock:
                if self._batch is not None and self._batch["batch_id"] == batch_id \
                        and self._batch["status"] == "running":
                    self._batch["status"] = "failed"
                    self._batch["error"] = f"校准线程异常：{exc}"
                    self._batch["finished_at_ms"] = round(time.monotonic() * 1000)

    def _wait_until_simulation_idle(self, batch_id: str) -> bool:
        """两张样图之间等待已受理仿真跑完；返回 False 表示批次被取消。"""
        with self._lock:
            while self._active_simulations > 0:
                if self._batch is None or self._batch["batch_id"] != batch_id:
                    return False
                if self._batch["cancel"]:
                    self._mark_cancelled_locked()
                    return False
                self._cond.wait(timeout=IDLE_WAIT_TIMEOUT)
            if self._batch["cancel"]:
                self._mark_cancelled_locked()
                return False
            return True

    def _measure_one_with_retries(self, batch_id: str, index: int) -> None:
        sample = self._samples[index]
        with self._lock:
            item = self._batch["samples"][index]

        while True:
            with self._lock:
                if self._batch is None or self._batch["batch_id"] != batch_id:
                    return
                if self._batch["cancel"]:
                    self._mark_cancelled_locked()
                    return
                item["attempts"] += 1
                attempt_no = item["attempts"]
                item["state"] = "measuring"
                item["invalidated_by_simulation"] = False
                item["last_error"] = None
                # 快照测量前已存在的仿真窗口数：测量结束后若窗口变多，
                # 说明测量期间有仿真（成功或报错）完成，一律按重叠风险重测，
                # 消除“测量结束到重新拿锁之间”的竞态窗口。
                windows_before = len(self._sim_windows)

            # 测量在锁外执行（纯 CPU 工作），仿真请求线程仍可登记插队。
            # 用 monotonic 时钟包住整次测量，得到精确的执行窗口，供与仿真
            # 窗口做重叠判断；CPU 用时仍以 measure_fn 内部的 process_time 为准。
            wall_start = time.monotonic()
            try:
                cpu_ms, _wall_ms = self._measure_fn(sample)
            except Exception as exc:  # noqa: BLE001 - 单张失败可重测/可失败
                with self._lock:
                    item["last_error"] = f"缩放测量异常：{exc}"
                    if attempt_no >= MAX_ATTEMPTS_PER_SAMPLE:
                        self._fail_batch_locked(
                            f"样图 {sample.id} 连续 {attempt_no} 次测量均报错：{exc}"
                        )
                        return
                    item["state"] = "invalidated"
                    continue
            wall_end = time.monotonic()

            with self._lock:
                if self._batch is None or self._batch["batch_id"] != batch_id:
                    return
                item["cpu_ms"] = cpu_ms
                # 内部统一存 monotonic 秒，仅在状态输出时换算成毫秒。
                item["wall_start"] = wall_start
                item["wall_end"] = wall_end
                item["wall_start_ms"] = round(wall_start * 1000)
                item["wall_end_ms"] = round(wall_end * 1000)

                if cpu_ms <= 0:
                    # 进程 CPU 用时四舍五入为 0 说明工作量小到测不准，重测。
                    item["last_error"] = "缩放阶段 CPU 用时为 0，样本测不准，重测"
                    item["state"] = "invalidated"
                    if attempt_no >= MAX_ATTEMPTS_PER_SAMPLE:
                        self._fail_batch_locked(
                            f"样图 {sample.id} 连续 {attempt_no} 次测量 CPU 用时均为 0"
                        )
                        return
                    continue

                # 重叠判断双保险：
                # 1) 测量期间有新仿真窗口登记（窗口数增加）；
                # 2) 本测量窗口与任一仿真窗口在 monotonic 轴上相交。
                new_window_appeared = len(self._sim_windows) > windows_before
                if new_window_appeared or \
                        self._overlaps_any_simulation_locked(wall_start, wall_end):
                    item["state"] = "invalidated"
                    item["invalidated_by_simulation"] = True
                    item["last_error"] = "测量时段与仿真执行时段重叠，样本作废重测"
                    if attempt_no >= MAX_ATTEMPTS_PER_SAMPLE:
                        self._fail_batch_locked(
                            f"样图 {sample.id} 已重测 {attempt_no} 次仍与仿真时段重叠"
                        )
                        return
                    continue

                item["state"] = "valid"
                self._recompute_total_locked()
                return

    # ------------------------------------------------------------------
    # 锁内辅助
    # ------------------------------------------------------------------

    def _invalidate_overlapped_locked(self, sim_start: float,
                                      sim_end: float) -> None:
        if self._batch is None or self._batch["status"] != "running":
            return
        for item in self._batch["samples"]:
            if item["state"] not in ("valid", "measuring"):
                continue
            ws, we = item.get("wall_start"), item.get("wall_end")
            if ws is None or we is None:
                continue
            if _intervals_overlap(ws, we, sim_start, sim_end):
                item["state"] = "invalidated"
                item["invalidated_by_simulation"] = True
                item["last_error"] = "测量时段与仿真执行时段重叠，样本作废重测"
        self._recompute_total_locked()

    def _overlaps_any_simulation_locked(self, wall_start: float,
                                        wall_end: float) -> bool:
        return any(
            _intervals_overlap(wall_start, wall_end,
                               float(win["start"]), float(win["end"]))
            for win in self._sim_windows
        )

    def _recompute_total_locked(self) -> None:
        total = sum(int(item["cpu_ms"]) for item in self._batch["samples"]
                    if item["state"] == "valid" and item["cpu_ms"] is not None)
        self._batch["total_cpu_ms"] = total

    def _complete_batch(self, batch_id: str) -> None:
        with self._lock:
            if self._batch is None or self._batch["batch_id"] != batch_id:
                return
            if self._batch["status"] != "running":
                return
            valid = [it for it in self._batch["samples"] if it["state"] == "valid"]
            if len(valid) != self._batch["requested_count"]:
                self._fail_batch_locked(
                    "批次结束时有效样本数不足（内部状态异常），请重新校准"
                )
                return
            self._recompute_total_locked()
            self._batch["status"] = "done"
            self._batch["finished_at_ms"] = round(time.monotonic() * 1000)
            self._last_success = {
                "batch_id": self._batch["batch_id"],
                "total_cpu_ms": self._batch["total_cpu_ms"],
                "requested_count": self._batch["requested_count"],
                "finished_at_ms": self._batch["finished_at_ms"],
                "samples": [
                    {
                        "sample_id": it["sample_id"],
                        "cpu_ms": it["cpu_ms"],
                        "attempts": it["attempts"],
                    }
                    for it in self._batch["samples"]
                ],
            }

    def _fail_batch_locked(self, message: str) -> None:
        if self._batch is None:
            return
        self._batch["status"] = "failed"
        self._batch["error"] = message
        self._batch["finished_at_ms"] = round(time.monotonic() * 1000)
        # 关键：失败不清空 _last_success，回填仍取上次成功值。

    def _mark_cancelled_locked(self) -> None:
        if self._batch is None or self._batch["status"] != "running":
            return
        self._batch["status"] = "cancelled"
        self._batch["error"] = "校准已被手动取消"
        self._batch["finished_at_ms"] = round(time.monotonic() * 1000)


# 进程内单例（gunicorn -w 1 下即全服务唯一校准管理器）。
calibration_manager = CalibrationManager()
