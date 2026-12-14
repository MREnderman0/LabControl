"""One overview start groups its selected devices under one immutable save batch."""

import csv
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QVBoxLayout, QWidget

from lab_control.application.config import ConnectionConfig
from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.instruments import AcquisitionRequest, ValidationError
from lab_control.ui.controller import WorkspaceController
from lab_control.ui.pages.monitoring.dashboard import MonitoringDashboard

START = datetime(2026, 10, 26, 23, 59, 59, 999000, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def overview(qtbot, tmp_path):
    with ApplicationRuntime(root=tmp_path / "runtime", hardware=False) as runtime:
        keys = []
        for index in range(4):
            key = runtime.add(ConnectionConfig(f"mock://batch-meter-{index}", "joinwit.jw8105", "mock"))
            runtime.connect(key).result(3)
            if index < 3:
                runtime.bind_slot(key, f"optical_power_meter:{index + 1}", "general")
            keys.append(key)
        source = runtime.add(ConnectionConfig("mock://batch-supply", "keithley.2231a", "mock"))
        runtime.connect(source).result(3)
        parent = QWidget()
        qtbot.addWidget(parent)
        layout = QVBoxLayout(parent)
        controller = WorkspaceController(runtime, parent)
        controller.timer.stop()
        runtime.monitoring.enable_settings_sync(False)
        dashboard = MonitoringDashboard(controller, parent)
        layout.addWidget(dashboard)
        try:
            yield runtime, controller, dashboard, keys, source
        finally:
            controller.close()


def select(dashboard, keys):
    for key, card in dashboard.cards.items():
        card.enabled.setChecked(key in keys)


def test_overview_owns_only_the_batch_it_started(overview, qtbot):
    runtime, _, dashboard, keys, _ = overview
    independent, selected = keys[:2]
    select(dashboard, [selected])
    service = runtime.monitoring
    service.start(
        independent, (AcquisitionRequest("scalar", quantity="power"),), interval=0.1, recording=True
    )
    task = service.tasks[independent]
    dashboard.refresh()
    assert dashboard.sample_button.text() == "一键开始采样"
    dashboard.toggle_sampling()
    finish_batch(runtime, dashboard, [selected], qtbot)
    assert service.tasks[independent] is task and task.running and task.recording
    service.stop(independent).result(10)


def test_timed_overview_counts_only_after_recording_preparation(overview, qtbot, monkeypatch):
    runtime, _, dashboard, keys, _ = overview
    selected = keys[0]
    select(dashboard, [selected])
    release = threading.Event()
    create = runtime.repository.create_recording

    def prepare(*args, **kwargs):
        assert release.wait(8)
        return create(*args, **kwargs)

    monkeypatch.setattr(runtime.repository, "create_recording", prepare)
    dashboard.duration_input.setText("1")
    try:
        dashboard.toggle_sampling()
        task = runtime.monitoring.tasks[selected]
        qtbot.wait(1150)
        assert task.running and task.recording_preparation and dashboard._timed_stop_timer.isActive()
    finally:
        release.set()
    qtbot.waitUntil(lambda: not dashboard._timed_stop_timer.isActive(), timeout=6000)
    runtime.monitoring.stop(selected).result(10)
    assert task.sequence and task.recorder.committed


def finish_batch(runtime, dashboard, keys, qtbot):
    service = runtime.monitoring
    qtbot.waitUntil(
        lambda: all(
            service.snapshots().get(key, {}).get("recording_state", {}).get("committed", 0) for key in keys
        ),
        timeout=8000,
    )
    recorders = [service.tasks[key].recorder for key in keys]
    dashboard.stop()
    for key, recorder in zip(keys, recorders, strict=True):
        service.stop(key).result(5)
        recorder.finished.result(5)
        assert not recorder.error and not recorder.csv_error
    return recorders


def metadata(recorder):
    return json.loads((recorder.folder / "_raw" / "recording.json").read_text(encoding="utf-8"))


def test_one_click_groups_meters_and_other_types_and_restart_creates_new_batch(overview, qtbot, monkeypatch):
    runtime, controller, dashboard, keys, source = overview
    monkeypatch.setattr("lab_control.storage.paths.local_now", lambda: START)
    selected = [*keys[:3], source]
    select(dashboard, selected)
    folders = []
    for _ in range(2):
        dashboard.toggle_sampling()
        recorders = finish_batch(runtime, dashboard, selected, qtbot)
        parents = {recorder.folder.parent for recorder in recorders}
        assert len(parents) == 1
        batch_folder = parents.pop()
        folders.append(batch_folder)
        assert batch_folder.parent == runtime.repository.data_root / "批量采集" / "2026-10-26"
        assert len([p for p in batch_folder.iterdir() if p.is_dir()]) == 4
        manifest = json.loads((batch_folder / "batch.json").read_text(encoding="utf-8"))
        assert manifest["members"] == {r.folder.name: metadata(r)["run_id"] for r in recorders}
        manifests = [metadata(recorder) for recorder in recorders]
        assert len({item["batch_id"] for item in manifests}) == 1
        assert all(
            item["scope"] == "batch" and item["started_local"] == START.isoformat() for item in manifests
        )
        for index, recorder in enumerate(recorders[:3], 1):
            assert f"功率计{index}" in recorder.folder.name
            assert metadata(recorder)["slot_label"] == f"功率计{index}"
            with (recorder.folder / "数据_00001.csv").open(encoding="utf-8-sig", newline="") as stream:
                assert {row["设备槽位"] for row in csv.DictReader(stream)} == {f"功率计{index}"}
            assert "采集批次：" in (recorder.folder / "记录说明.txt").read_text(encoding="utf-8-sig")
        assert keys[3] not in runtime.monitoring.tasks
        assert not (runtime.repository.data_root / "单设备采集").exists()
        controller.poll()
    assert folders[0] != folders[1] and all(folder.is_dir() for folder in folders)


@pytest.mark.parametrize("count", [0, 1])
def test_empty_selection_does_not_save_and_single_selection_keeps_single_device_layout(
    overview, qtbot, count
):
    runtime, controller, dashboard, keys, _ = overview
    select(dashboard, keys[:count])
    messages = []
    controller.message.connect(messages.append)
    dashboard.toggle_sampling()
    if not count:
        assert not runtime.monitoring.tasks and messages
        assert not runtime.repository.data_root.exists()
        return
    recorder = finish_batch(runtime, dashboard, keys[:1], qtbot)[0]
    assert recorder.folder.is_relative_to(runtime.repository.data_root / "单设备采集")
    assert metadata(recorder)["scope"] == "single_device" and metadata(recorder)["batch_id"] is None
    assert not (runtime.repository.data_root / "批量采集").exists()


def test_slow_preparation_keeps_one_root_and_batch_across_midnight_and_directory_change(
    overview, qtbot, tmp_path, monkeypatch
):
    runtime, _, dashboard, keys, _ = overview
    selected = keys[:3]
    select(dashboard, selected)
    clock = [START]
    monkeypatch.setattr("lab_control.storage.paths.local_now", lambda: clock[0])
    original_root = runtime.repository.data_root
    entered, release = threading.Event(), threading.Event()
    factory = runtime.repository.create_recording

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return factory(*args, **kwargs)

    monkeypatch.setattr(runtime.repository, "create_recording", delayed)
    try:
        dashboard.toggle_sampling()
        assert entered.wait(3)
        assert not original_root.exists()
        pulses = []
        QTimer.singleShot(0, lambda: pulses.append(True))
        qtbot.waitUntil(lambda: bool(pulses))
        clock[0] += timedelta(seconds=2)
        runtime.repository.set_data_root(tmp_path / "next-root")
    finally:
        release.set()
    recorders = finish_batch(runtime, dashboard, selected, qtbot)
    assert len({r.folder.parent for r in recorders}) == 1
    assert all(r.folder.is_relative_to(original_root / "批量采集" / "2026-10-26") for r in recorders)
    assert all(metadata(r)["started_local"] == START.isoformat() for r in recorders)
    assert not list(runtime.repository.data_root.rglob("recording.json"))


def test_one_device_preparation_failure_does_not_relocate_or_stop_batch_peers(overview, qtbot, monkeypatch):
    runtime, controller, dashboard, keys, _ = overview
    select(dashboard, keys[:3])
    factory = runtime.repository.create_recording
    attempted = []
    messages = []
    controller.message.connect(messages.append)

    def selective_failure(*args, **kwargs):
        context = kwargs["context"]
        attempted.append(context)
        if context.device_id == keys[1]:
            raise PermissionError("fixture batch device cannot write")
        return factory(*args, **kwargs)

    monkeypatch.setattr(runtime.repository, "create_recording", selective_failure)
    dashboard.toggle_sampling()
    recorders = finish_batch(runtime, dashboard, [keys[0], keys[2]], qtbot)
    qtbot.waitUntil(lambda: runtime.monitoring.tasks[keys[1]].recording_preparation is None)
    controller.poll()
    assert any("fixture batch device cannot write" in message for message in messages)
    assert not runtime.monitoring.tasks[keys[1]].running
    assert not runtime.sessions.sessions[keys[1]].recording
    assert len({context.batch for context in attempted}) == 1
    assert all(context.batch is not None for context in attempted)
    assert len({recorder.folder.parent for recorder in recorders}) == 1
    assert not (runtime.repository.data_root / "单设备采集").exists()


def test_batch_context_cannot_be_silently_used_for_nonrecording_monitor(overview):
    runtime, _, _, keys, _ = overview
    batch = runtime.repository.new_batch_context()
    with pytest.raises(ValidationError, match="requires recording"):
        runtime.monitoring.start(keys[0], (AcquisitionRequest("scalar", quantity="power"),), batch=batch)
    assert not runtime.monitoring.tasks and not batch.folder.exists()


@pytest.mark.parametrize("slow_stage", ["read", "write", "prepare"])
def test_restart_waits_for_all_selected_devices_to_drain_but_not_csv(
    overview, qtbot, monkeypatch, slow_stage
):
    from lab_control.storage.recording_workers import CsvConversionSupervisor

    runtime, controller, dashboard, keys, source = overview
    service = runtime.monitoring
    selected = [keys[0], keys[1], source]
    slow = keys[1]
    select(dashboard, selected)
    entered, release, release_csv = threading.Event(), threading.Event(), threading.Event()
    factory = runtime.repository.create_recording
    convert = CsvConversionSupervisor.run

    def hold_csv(supervisor):
        supervisor.recording.thread.join()
        if supervisor.recording.committed:
            assert release_csv.wait(15)
        convert(supervisor)

    def create(*args, **kwargs):
        is_slow = kwargs["context"].device_id == slow
        if is_slow and slow_stage == "prepare":
            entered.set()
            assert release.wait(15)
        recorder = factory(*args, **kwargs)
        if is_slow and slow_stage == "write":
            append = recorder.segments.append

            def delayed_write(sequence, batch):
                entered.set()
                assert release.wait(15)
                return append(sequence, batch)

            recorder.segments.append = delayed_write
        return recorder

    if slow_stage == "read":
        adapter = runtime.sessions.sessions[slow].adapter
        acquire = adapter.acquire

        def delayed_read(request):
            entered.set()
            assert release.wait(15)
            return acquire(request)

        monkeypatch.setattr(adapter, "acquire", delayed_read)
    monkeypatch.setattr(runtime.repository, "create_recording", create)
    monkeypatch.setattr(CsvConversionSupervisor, "run", hold_csv)
    try:
        dashboard.sample_button.click()
        qtbot.waitUntil(entered.is_set, timeout=4000)
        qtbot.waitUntil(
            lambda: all(
                service.snapshots()[key]["recording_state"].get("committed", 0) for key in (keys[0], source)
            ),
            timeout=4000,
        )
        previous = {key: service.tasks[key] for key in selected}
        dashboard.sample_button.click()
        qtbot.waitUntil(lambda: previous[keys[0]].recorder.binary_done, timeout=4000)
        # The slot also guards a queued click, independently of button disabling.
        dashboard.toggle_sampling()
        assert all(service.tasks[key] is previous[key] for key in selected)
        assert not any(service.tasks[key].running for key in selected)
        assert not dashboard.sample_button.isEnabled()
        assert "正在停止" in dashboard.sample_button.text()
        assert service.snapshots()[slow]["stopping"]
        release.set()
        qtbot.waitUntil(lambda: not any(service.snapshots()[key]["stopping"] for key in selected))
        controller.poll()
        assert dashboard.sample_button.isEnabled()
        assert dashboard.sample_button.text() == "一键开始采样"
        old_recorder = previous[keys[0]].recorder
        assert not old_recorder.finished.done(), "CSV must not hold up the next acquisition"
        assert not any(service.tasks[key].running for key in selected)
        dashboard.sample_button.click()
        qtbot.waitUntil(
            lambda: all(
                service.tasks[key] is not previous[key]
                and service.snapshots()[key]["recording_state"].get("committed", 0)
                for key in selected
            ),
            timeout=4000,
        )
        new_recorders = [service.tasks[key].recorder for key in selected]
        assert len({recorder.folder.parent for recorder in new_recorders}) == 1
        assert new_recorders[0].folder.parent != old_recorder.folder.parent
    finally:
        release.set()
        release_csv.set()
    finish_batch(runtime, dashboard, selected, qtbot)
