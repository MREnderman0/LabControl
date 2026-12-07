"""Read-only desktop recording and bounded MCP start/stop, replay and CSV verification."""

import argparse
import math
import os
import time
from pathlib import Path
from uuid import uuid4

from lab_control.application.agents.policy import INTERNAL_CLIENT
from lab_control.domain.connections import ConnectionConfig
from lab_control.instruments.common.sdk_acceptance import SdkBatch, result_exit_code
from lab_control.storage.recording import read_frames


def exercise(batch, *, seconds=5.0):
    # An offscreen real desktop page still uses the production controller/session.
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from lab_control.app import load_stylesheet
    from lab_control.ui.pages.monitoring.optical_power import OpticalPowerMonitoringPage
    from lab_control.ui.real_window import RealWindow

    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    app.setStyleSheet(load_stylesheet())
    runtime, key = batch.runtime, batch.key
    window = RealWindow(runtime)
    window.show()
    window.navigate("仪器测控", "optical_power_meter", key)
    page = window.stack.currentWidget()
    assert isinstance(page, OpticalPowerMonitoringPage)

    def wait_for(predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            time.sleep(0.02)
        raise TimeoutError("Recording state did not complete")

    def hold():
        deadline = time.monotonic() + seconds
        wait_for(lambda: time.monotonic() >= deadline, seconds + 2)

    def verify(folder):
        frames = [f for p in sorted(Path(folder).rglob("segment-*.sqlite3")) for f in read_frames(p)]
        assert frames, "No committed recording frames"
        for frame in frames:
            for sample in frame["measurements"]:
                assert sample["unit"] == "W" and sample["quantity"] == "power"
                assert len(sample["values"]) == 1 and math.isfinite(float(sample["values"][0]))
                metadata = sample["metadata"]
                assert metadata["raw_unit"] in {"W", "DBM"}
                assert math.isfinite(metadata["raw_value"]) and metadata["wavelength_nm"] > 0
        exports = list(Path(folder).rglob("*.csv"))
        assert exports and all(p.stat().st_size for p in exports), "CSV export missing"
        return {"folder": str(folder), "replayed_frames": len(frames), "csv_files": [str(p) for p in exports]}

    try:
        batch.phase = "desktop_recording"
        wait_for(page.start_button.isEnabled)
        page.start_button.click()
        wait_for(lambda: runtime.monitoring.latest(key, "scalar", "power") is not None)
        wait_for(page.record_button.isEnabled)
        page.record_button.click()
        wait_for(lambda: runtime.monitoring.tasks[key].recorder is not None)
        recorder = runtime.monitoring.tasks[key].recorder
        hold()
        page.start_button.click()
        wait_for(lambda: recorder.finished.done(), 30)
        recorder.finished.result()
        batch.mark("desktop_recording", evidence=verify(recorder.folder))
        batch.phase = "mcp_recording"
        service = runtime.agent
        grant = service.policy.create_grant(
            INTERNAL_CLIENT,
            [key],
            ["view", "record", "monitor", "stop", "results"],
            channels=[1],
            operations=[],
            limits={},
            asset_confirmed=True,
        )
        request = {"kind": "scalar", "quantity": "power", "points": 1}
        request_id = uuid4().hex
        task = service.start_recording(INTERNAL_CLIENT, grant, key, request, request_id + "-record", 0.2)
        wait_for(
            lambda: (
                runtime.monitoring.tasks[key].recorder is not None
                and runtime.monitoring.tasks[key].recorder is not recorder
            )
        )
        recorder = runtime.monitoring.tasks[key].recorder
        hold()
        stop = service.stop_task(INTERNAL_CLIENT, grant, task["id"], request_id + "-stop")
        wait_for(
            lambda: service.get_task_status(INTERNAL_CLIENT, grant, stop["id"])["state"] == "completed", 30
        )
        wait_for(
            lambda: service.get_task_status(INTERNAL_CLIENT, grant, task["id"])["state"] == "completed", 30
        )
        artifacts = service.list_artifacts(INTERNAL_CLIENT, grant, task["id"])
        assert any(a["name"].endswith(".csv") for a in artifacts)
        batch.mark("mcp_recording", evidence=verify(recorder.folder), task=task["id"], artifacts=artifacts)
    finally:
        window.timer.stop()
        window.controller.close()
        window.closing = True
        window.bridge.worker.shutdown()
        window.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--serial", required=True)
    args = parser.parse_args()
    config = ConnectionConfig(args.resource, "thorlabs.pm100d2", "tlpmx", expected_serial=args.serial)
    with SdkBatch(
        config, "PM100D2", "Desktop recording and MCP 5-second start/stop; replay and export"
    ) as batch:
        exercise(batch)
        batch.report["final_state"] = batch.call("status").values
    print(batch.folder)
    raise SystemExit(result_exit_code(batch.folder))


if __name__ == "__main__":
    main()
