"""Flask 试跑页：页面路由 + 试跑 API + 缩图 CPU 用时校准 API。

启动（容器内）：
    gunicorn -w 1 -b 0.0.0.0:8000 app.web:app
本地开发：
    python -m app.web            # 或 flask --app app.web run --debug
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from flask import Flask, jsonify, render_template, request

from .calibration import CalibrationError, calibration_manager
from .scenario import default_payload
from .simulator import ScenarioError, run_scenario

logger = logging.getLogger("preview-trial")


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    # Flask 3 用 JSON Provider 控制中文输出（旧的 JSON_AS_ASCII 配置已失效）。
    app.json.ensure_ascii = False

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok", "service": "preview-cpu-trial"})

    @app.get("/api/defaults")
    def defaults():
        return jsonify(default_payload())

    @app.post("/api/simulate")
    def simulate():
        payload = request.get_json(silent=True)
        if payload is None:
            # 连合法 JSON 都没有：仍登记一个仿真窗口（报错同样占用执行时段），
            # 让与之重叠的校准样本作废重测。
            wall_start = time.monotonic()
            calibration_manager.begin_simulation()
            try:
                return jsonify(
                    {"error": "请求体必须是 JSON（Content-Type: application/json）"}
                ), 400
            finally:
                calibration_manager.end_simulation(
                    wall_start, time.monotonic(), ok=False
                )

        # 登记“已受理仿真”：校准后台线程会让它排到尚未开测的样图前面。
        calibration_manager.begin_simulation()
        wall_start = time.monotonic()
        ok = False
        try:
            result = run_scenario(payload)
            ok = True
            return jsonify(result)
        except ScenarioError as exc:
            logger.info("场景校验失败: %s", exc)
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001 - 页面需要把任何引擎异常显示出来
            logger.exception("试跑失败")
            return jsonify({"error": f"试跑引擎内部错误：{exc}"}), 500
        finally:
            # 无论成功还是报错都登记窗口：报错的仿真也会触发重叠样本重测。
            calibration_manager.end_simulation(
                wall_start, time.monotonic(), ok=ok
            )

    # ------------------------------------------------------------------
    # 缩图 CPU 用时校准（服务一次只校准一批）
    # ------------------------------------------------------------------

    @app.get("/api/calibration")
    def calibration_status():
        return jsonify(calibration_manager.get_status())

    @app.get("/api/calibration/samples")
    def calibration_samples():
        return jsonify({
            "available": calibration_manager.sample_count,
            "samples": calibration_manager.sample_metas(),
        })

    @app.post("/api/calibration/start")
    def calibration_start():
        body = request.get_json(silent=True) or {}
        raw_count = body.get("sample_count")
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            return jsonify({"error": "校准张数 sample_count 必须是整数"}), 400
        try:
            status = calibration_manager.start(count)
        except CalibrationError as exc:
            message = str(exc)
            # 张数越界是请求参数问题（400）；已有批次在跑是冲突（409）。
            code = 409 if "一次只校准一批" in message else 400
            return jsonify({"error": message}), code
        return jsonify(status), 202

    @app.post("/api/calibration/cancel")
    def calibration_cancel():
        try:
            status = calibration_manager.cancel()
        except CalibrationError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify(status)

    @app.post("/api/calibration/apply")
    def calibration_apply():
        body = request.get_json(silent=True) or {}
        task_id = body.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            return jsonify({"error": "task_id 不能为空"}), 400
        try:
            total_ms = calibration_manager.last_success_total_ms()
        except CalibrationError as exc:
            return jsonify({"error": str(exc)}), 409
        last = calibration_manager.get_last_success()
        return jsonify({
            "task_id": task_id,
            "cpu_ms": total_ms,
            "source_batch_id": last["batch_id"] if last else None,
            "requested_count": last["requested_count"] if last else None,
        })

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
