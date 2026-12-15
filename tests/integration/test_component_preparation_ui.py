import threading
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QPushButton

from lab_control.application.runtime import ApplicationRuntime
from lab_control.deployment import materials
from lab_control.domain.instruments import DeviceError
from lab_control.ui.pages import component_preparation as ui

COMMON = {"msvc-runtime", "rs-visa"}


def runtime(root):
    value = SimpleNamespace(
        configurations=(),
        inventory=SimpleNamespace(all=lambda: ()),
        repository=SimpleNamespace(root=root),
        hardware=True,
        active=False,
    )
    value.begin_maintenance = lambda: setattr(value, "active", True)
    value.end_maintenance = lambda: setattr(value, "active", False)
    return value


def missing_components(*args, selected_components, **kwargs):
    return {
        "state": "complete",
        "items": [{"id": key, "state": "missing", "reason": "fixture"} for key in selected_components],
    }


@pytest.mark.parametrize("state", ["incompatible", "unknown", "ok"])
def test_only_confirmed_older_vc_can_stage_a_manual_update(qtbot, tmp_path, state):
    calls, opened = [], []
    key = "msvc-runtime"

    def inspect(*args, **kwargs):
        return {"items": [{"id": key, "state": state, "reason": "fixture"}]}

    def prepare(ids, **kwargs):
        calls.append(ids)
        kwargs["progress"]({"id": key, "state": "prepared", "path": "vc_redist.x64.exe"})
        return {"passed": True}

    rt = runtime(tmp_path)
    panel = ui.ComponentPreparationPanel(rt, preparer=prepare, inspector=inspect, launcher=opened.append)
    qtbot.addWidget(panel)
    try:
        panel._add([key], replace=True)
        component = panel.catalog[key]
        assert component["url"] == materials.sources(component)[0]["url"]
        assert component["sha256"] in component["url"].lower()
        panel.prepare_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        if state == "incompatible":
            assert calls == [[key]]
            assert "更新包已校验" in panel.status.text()
            assert "vc_redist.x64.exe" in panel.details.toPlainText()
        else:
            assert not calls
        assert not panel.install_button.isEnabled() and not opened and not rt.active
    finally:
        panel.shutdown()


def test_selection_download_and_explicit_installer_click(qtbot, tmp_path, monkeypatch):
    calls, opened = [], []
    state = {"value": "missing"}

    def inspect(*args, **kwargs):
        return {"items": [{"id": "msvc-runtime", "state": state["value"], "reason": "fixture"}]}

    def prepare(ids, **kwargs):
        calls.append(ids)
        kwargs["progress"]({"id": "msvc-runtime", "state": "prepared"})
        return {"passed": True}

    rt = runtime(tmp_path)
    panel = ui.ComponentPreparationPanel(rt, preparer=prepare, inspector=inspect, launcher=opened.append)
    qtbot.addWidget(panel)
    monkeypatch.setattr(ui, "verify_component", lambda *a: {"state": "verified"})
    monkeypatch.setattr(ui, "check_file", lambda *a: None)
    try:
        assert set(panel.selected()) == COMMON
        for key in COMMON:
            panel.rows[key].setCheckState(0, Qt.CheckState.Unchecked)
        assert panel.selected() == []
        assert calls == opened == []
        panel.prepare()
        assert not calls
        panel.rows["msvc-runtime"].setCheckState(0, Qt.CheckState.Checked)
        panel.table.setCurrentItem(panel.rows["msvc-runtime"])
        panel.prepare_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert calls == [["msvc-runtime"]]
        assert opened == [] and not rt.active
        assert "未安装" in panel.rows["msvc-runtime"].text(2)
        panel.install_button.click()
        qtbot.waitUntil(lambda: len(opened) == 1)
        assert rt.active
        panel.recheck_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert not rt.active
        assert "未检测到组件" in panel.rows["msvc-runtime"].text(2)
        assert "检查完成" in panel.status.text()
        state["value"] = "ok"
        panel.prepare_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert "设备未验收" in panel.rows["msvc-runtime"].text(2)
        assert calls == [["msvc-runtime"]]  # Already detected compatible runtime is reused.
        assert not panel.install_button.isEnabled()
        assert panel.results["msvc-runtime"]["state"] == "prepared"
        state["value"] = "missing"
        panel.prepare_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert panel.inspections["msvc-runtime"]["state"] == "missing"
        assert panel.install_button.isEnabled()
    finally:
        panel.shutdown()


def test_recheck_unknown_preserves_prepared_materials_without_claiming_failure(qtbot, tmp_path):
    panel = ui.ComponentPreparationPanel(
        runtime(tmp_path),
        inspector=lambda *a, **k: {
            "items": [{"id": "rs-visa", "state": "unknown", "reason": "candidate found; version unverified"}]
        },
    )
    qtbot.addWidget(panel)
    try:
        panel.rows["rs-visa"].setCheckState(0, Qt.CheckState.Checked)
        panel.update_item({"id": "rs-visa", "state": "prepared", "path": "fixture"})
        panel.recheck()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert panel.results["rs-visa"]["state"] == "prepared"
        assert panel.results["rs-visa"]["path"] == "fixture"
        assert "待核实" in panel.rows["rs-visa"].text(2)
        assert "准备失败" not in panel.rows["rs-visa"].text(2)
    finally:
        panel.shutdown()


def test_busy_session_or_failed_verification_cannot_launch(qtbot, tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    opened = []
    panel = ui.ComponentPreparationPanel(rt, inspector=missing_components, launcher=opened.append)
    qtbot.addWidget(panel)
    panel.table.setCurrentItem(panel.rows["msvc-runtime"])
    panel.inspections["msvc-runtime"] = {"state": "missing"}
    panel.results["msvc-runtime"] = {"state": "prepared"}
    try:
        rt.begin_maintenance = lambda: (_ for _ in ()).throw(DeviceError("设备正在使用", "maintenance_busy"))
        panel.install()
        assert "正在使用" in panel.status.text()
        assert not opened and not panel.installing
        rt.begin_maintenance = lambda: setattr(rt, "active", True)
        monkeypatch.setattr(ui, "verify_component", lambda *a: {"state": "invalid", "error": "hash failed"})
        panel.install()
        qtbot.waitUntil(lambda: not panel.installing)
        assert not opened and not rt.active
        assert "hash failed" in panel.status.text()
    finally:
        panel.shutdown()


@pytest.mark.parametrize("stock", [False, True])
def test_inventory_only_recommends_models_without_implicit_download(qtbot, tmp_path, stock):
    rt = runtime(tmp_path)
    if stock:
        rt.inventory.all = lambda: [
            {"config": {"resource": "fixture", "adapter": model, "transport": kind}}
            for model, kind in (("ni.9230", "nidaqmx"), ("pico.6404e", "pico"), ("thorlabs.pm100d", "pm100d"))
        ]
    panel = ui.ComponentPreparationPanel(rt, preparer=lambda *a, **k: pytest.fail("download"))
    qtbot.addWidget(panel)
    try:
        expected = {"msvc-runtime"} if stock else COMMON
        assert set(panel.selected()) == expected
        for key in ("ni-daqmx", "pico-sdk", "thorlabs-opm"):
            assert ("推荐" in panel.rows[key].text(2)) == stock
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        titles = [panel.device_choice.itemText(i) for i in range(panel.device_choice.count())]
        for adapter in ("pico.6404e", "thorlabs.pm100d"):
            title = DEVICE_DEFINITIONS[adapter].documentation.title
            assert titles.count(title) == 1
            assert panel.device_choice.itemData(titles.index(title)) == list(
                DEVICE_DEFINITIONS[adapter].deployment_components
            )
        assert "PicoScope 6404E / PicoSDK" not in titles
        assert "Thorlabs PM100D / TLPMX" not in titles
        panel.device_choice.setCurrentIndex(
            titles.index(DEVICE_DEFINITIONS["pico.6404e"].documentation.title)
        )
        assert set(panel.selected()) == expected | {"pico-sdk"}
        assert not panel.busy()
    finally:
        panel.shutdown()


def test_first_run_can_skip_without_download_and_is_not_repeated(qtbot, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "lab_control.deployment.materials.download_file", lambda *a, **k: pytest.fail("implicit download")
    )
    rt = runtime(tmp_path)

    def skip():
        dialog = QApplication.activeModalWidget()
        next(b for b in dialog.findChildren(QPushButton) if "稍后" in b.text()).click()

    QTimer.singleShot(0, skip)
    ui.show_preparation(rt, None, first_run=True)
    assert (tmp_path / "maintenance/first-run.json").exists()
    ui.show_preparation(rt, None, first_run=True)
    (tmp_path / "maintenance/first-run.json").unlink()
    rt.hardware = False
    ui.show_preparation(rt, None, first_run=True)
    assert not (tmp_path / "maintenance/first-run.json").exists()


@pytest.mark.parametrize("activity", ["scan", "sessions", "recording", "batch"])
def test_runtime_maintenance_reservation_blocks_active_hardware(activity):
    # Exercise real admission methods without constructing any hardware backends.
    rt = ApplicationRuntime.__new__(ApplicationRuntime)
    rt.closed = False
    rt.sessions = SimpleNamespace(lock=threading.RLock(), sessions={}, maintenance_active=False)
    rt.discovery = SimpleNamespace(
        lock=threading.RLock(), is_scanning=False, closing=False, connection_batch_active=False, future=None
    )
    rt.monitoring = SimpleNamespace(snapshots=lambda: {})
    if activity == "scan":
        rt.discovery.is_scanning = True
        from concurrent.futures import Future

        rt.discovery.future = Future()
    elif activity == "sessions":
        rt.sessions.sessions["fixture"] = object()
    elif activity == "recording":
        rt.monitoring.snapshots = lambda: {"fixture": {"recording": True}}
    else:
        rt.discovery.connection_batch_active = True
    with pytest.raises(DeviceError):
        rt.begin_maintenance()
    assert not rt.sessions.maintenance_active
    rt.discovery.is_scanning = rt.discovery.connection_batch_active = False
    rt.discovery.future = None
    rt.sessions.sessions.clear()
    rt.monitoring.snapshots = lambda: {}
    rt.begin_maintenance()
    with pytest.raises(DeviceError, match="安装向导"):
        rt._check_connection_admission()
    from lab_control.discovery.service import DiscoveryService

    rt.discovery.sessions = rt.sessions
    with pytest.raises(DeviceError, match="安装向导"):
        DiscoveryService.scan(rt.discovery)
    rt.end_maintenance()
    assert not rt.sessions.maintenance_active


def test_unchecking_prepared_component_blocks_click_and_queued_launch(qtbot, tmp_path, monkeypatch):
    rt, opened = runtime(tmp_path), []
    entered, release = threading.Event(), threading.Event()

    def verify(*_args):
        entered.set()
        assert release.wait(5)
        return {"state": "verified"}

    monkeypatch.setattr(ui, "verify_component", verify)
    monkeypatch.setattr(ui, "check_file", lambda *a: None)
    panel = ui.ComponentPreparationPanel(rt, inspector=missing_components, launcher=opened.append)
    qtbot.addWidget(panel)
    try:
        row = panel.rows["msvc-runtime"]
        panel.table.setCurrentItem(row)
        panel.inspections["msvc-runtime"] = {"state": "missing"}
        panel.update_item({"id": "msvc-runtime", "state": "prepared"})
        row.setCheckState(0, Qt.CheckState.Unchecked)
        panel.install()
        assert not rt.active and not panel.install_button.isEnabled()
        row.setCheckState(0, Qt.CheckState.Checked)
        panel.install_button.click()
        qtbot.waitUntil(entered.is_set)
        row.setCheckState(0, Qt.CheckState.Unchecked)
        release.set()
        qtbot.waitUntil(lambda: not panel.installing)
        assert not opened and not rt.active and not panel.install_button.isEnabled()
    finally:
        release.set()
        panel.shutdown()


def test_model_dependency_selection_and_iso_instructions(qtbot, tmp_path):
    calls = []
    rt = runtime(tmp_path)

    def prepare(ids, **kwargs):
        calls.append(set(ids))
        return {"passed": True}

    panel = ui.ComponentPreparationPanel(rt, inspector=missing_components, preparer=prepare)
    qtbot.addWidget(panel)
    try:
        for key in COMMON:
            panel.rows[key].setCheckState(0, Qt.CheckState.Unchecked)
        panel.rows["kplusk-python-wrapper"].setCheckState(0, Qt.CheckState.Checked)
        panel.prepare()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert calls == [{"kplusk-library-win", "kplusk-python-wrapper"}]
        assert not rt.active
        panel.rows["kplusk-library-win"].setCheckState(0, Qt.CheckState.Unchecked)
        assert not panel.selected()
        panel.rows["ni-daqmx"].setCheckState(0, Qt.CheckState.Checked)
        panel.update_item({"id": "ni-daqmx", "state": "prepared", "path": str(tmp_path / "fixture.iso")})
        panel.table.setCurrentItem(panel.rows["ni-daqmx"])
        assert "fixture.iso" in panel.details.toPlainText() and "装载" in panel.details.toPlainText()
        assert not panel.install_button.isEnabled()
    finally:
        panel.shutdown()


@pytest.mark.parametrize("state", ["omit", "cancelled", "error", "unknown", "incompatible", "ok", "partial"])
def test_install_rechecks_target_and_fails_closed(state, qtbot, tmp_path, monkeypatch):
    rt, opened, reports = runtime(tmp_path), [], []
    key = "rs-visa"

    def inspect(*args, **kwargs):
        assert kwargs["scope"] == "selected"
        assert kwargs["selected_components"] == (key,)
        item = {"id": key, "state": state, "reason": "版本比安装包新"}
        if state == "omit":
            return {"state": "complete", "items": [{"id": "manifest", "state": "ok"}]}
        if state in {"cancelled", "partial"}:
            return {
                "state": "cancelled" if state == "cancelled" else "complete",
                "inspection_complete": False,
                "items": [dict(item, state="missing")],
            }
        return {"state": "complete", "items": [item]}

    def never_verify(*args):
        pytest.fail("an unconfirmed target must not proceed to the installer")

    monkeypatch.setattr(ui, "verify_component", never_verify)
    panel = ui.ComponentPreparationPanel(
        rt, inspector=inspect, launcher=opened.append, on_report=reports.append
    )
    qtbot.addWidget(panel)
    try:
        panel.inspections[key] = {"state": "missing"}
        panel.update_item({"id": key, "state": "prepared"})
        assert panel.install_button.isEnabled()
        panel.install_button.click()
        qtbot.waitUntil(lambda: not panel.busy())
        assert not rt.active and not opened and not panel.install_button.isEnabled()
        assert len(reports) == 1
        if state in {"omit", "partial", "error", "cancelled"}:
            assert reports[0]["state"] in {"error", "cancelled"}
            assert not reports[0]["inspection_complete"]
        elif state == "ok":
            assert "兼容" in panel.rows[key].text(2)
        elif state == "unknown":
            assert "版本比安装包新" in panel.details.toPlainText()
    finally:
        panel.shutdown()


def test_first_screen_focus_and_targeted_recheck(qtbot, tmp_path, monkeypatch):
    rt, opened, reports, calls = runtime(tmp_path), [], [], []
    rt.repository.data_root = tmp_path / "records"

    def inspect(*args, **kwargs):
        assert kwargs["scope"] == "selected" and kwargs["data_root"] == rt.repository.data_root
        calls.append(kwargs["selected_components"])
        report = missing_components(*args, **kwargs)
        if opened:
            report["items"][0]["state"] = "ok"
        return report

    def prepare(ids, **kwargs):
        for key in ids:
            kwargs["progress"]({"id": key, "state": "prepared"})
        return {"passed": True}

    monkeypatch.setattr(ui, "_verified_installer", lambda *a: tmp_path / "stub")
    panel = ui.ComponentPreparationPanel(
        rt, inspector=inspect, preparer=prepare, launcher=opened.append, on_report=reports.append
    )
    qtbot.addWidget(panel)
    try:
        panel.resize(814, 520)
        panel.show()
        qtbot.waitExposed(panel)
        for key in COMMON:
            assert (
                panel.table.viewport().rect().contains(panel.table.visualItemRect(panel.rows[key]).center())
            )
        assert not calls and not opened and panel.rows["ni-4882"].isHidden()
        panel.prepare_button.click()
        qtbot.waitUntil(panel.install_button.isEnabled)
        target = panel.current_id()
        assert target in COMMON and panel.catalog[target]["name"] in panel.status.text()
        assert not opened
        panel.install_button.click()
        qtbot.waitUntil(lambda: bool(opened))
        assert rt.active
        panel.recheck_button.click()
        qtbot.waitUntil(lambda: not panel.busy())
        assert not rt.active and len(reports) == 3
        assert set(calls[0]) == COMMON and calls[1:] == [(target,), (target,)]
        assert reports[-1]["items"][0]["state"] == "ok"
        assert "兼容" in panel.rows[target].text(2)
        assert panel.current_id() in COMMON - {target}
    finally:
        panel.shutdown()


def test_first_run_marker_error_does_not_prevent_return(qtbot, tmp_path):
    (tmp_path / "maintenance").write_text("conflict", encoding="utf-8")
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
    notice = ui.show_preparation(runtime(tmp_path), None, first_run=True)
    assert "下次启动将重试" in notice
    assert (tmp_path / "maintenance").read_text(encoding="utf-8") == "conflict"


@pytest.mark.parametrize("preparing", [True, False])
def test_scope_is_frozen_and_close_does_not_release_active_work(qtbot, tmp_path, preparing):
    rt, reports, prepared = runtime(tmp_path), [], []
    entered, release = threading.Event(), threading.Event()
    seen = []

    def slow(*args, selected_components, cancel):
        seen.append(cancel)
        entered.set()
        release.wait(2)
        return missing_components(selected_components=selected_components)

    panel = ui.ComponentPreparationPanel(
        rt, inspector=slow, preparer=prepared.append, on_report=reports.append
    )
    qtbot.addWidget(panel)
    try:
        panel._add(["kplusk-python-wrapper"], replace=True)
        expected = set(panel.selected())
        (panel.prepare if preparing else panel.recheck)()
        qtbot.waitUntil(entered.is_set)
        assert not panel.device_choice.isEnabled() and not panel.table.isEnabled()
        assert panel.cancel_button.isEnabled()
        panel.rows["kplusk-library-win"].setCheckState(0, Qt.CheckState.Unchecked)
        assert set(panel.selected()) == expected
        panel.shutdown()
        assert seen[0].is_set() and not panel.future.done() and rt.active == preparing
    finally:
        release.set()
        panel.shutdown()
    qtbot.waitUntil(lambda: panel.future.done() and not rt.active)
    assert not reports and not prepared


def test_group_requires_explicit_controller_and_offline_errors_are_visible(qtbot, tmp_path, monkeypatch):
    attempts = []

    def prepare(ids, **kwargs):
        attempts.append((ids, kwargs["caches"], kwargs["download"]))
        kwargs["progress"]({"id": "ftdi-vcp", "state": "blocked", "error": "校验失败，版本不符"})
        return {"passed": False}

    panel = ui.ComponentPreparationPanel(runtime(tmp_path), inspector=missing_components, preparer=prepare)
    qtbot.addWidget(panel)
    try:
        panel._add(["serial-interface"], replace=True)
        assert not panel.selected() and not panel.prepare_button.isEnabled()
        assert not panel.groups["serial-interface"].flags() & Qt.ItemFlag.ItemIsUserCheckable
        panel.rows["ftdi-vcp"].setCheckState(0, Qt.CheckState.Checked)
        panel.table.setCurrentItem(panel.rows["ftdi-vcp"])
        assert "没有在线来源" in panel.details.toPlainText()
        assert panel.catalog["ftdi-vcp"]["filename"] in panel.details.toPlainText()
        monkeypatch.setattr(ui.QFileDialog, "getExistingDirectory", lambda *args: str(tmp_path))
        panel.offline_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert attempts == [(["ftdi-vcp"], (tmp_path,), False)]
        assert "校验失败，版本不符" in panel.details.toPlainText()
        assert not panel.install_button.isEnabled()
    finally:
        panel.shutdown()


def test_no_download_attempt_for_offline_only_material(tmp_path, monkeypatch):
    monkeypatch.setattr(materials.urllib.request, "build_opener", lambda *a: pytest.fail("network"))
    with pytest.raises(ValueError, match="没有可用的在线来源.*fixture.zip"):
        materials.download_file({"filename": "fixture.zip"}, tmp_path / "fixture.zip")


def test_newer_unverified_product_skips_older_download(qtbot, tmp_path):
    def newer(*args, **kwargs):
        return {
            "state": "complete",
            "items": [{"id": "rs-visa", "state": "unknown", "reason": "已装 8.0.0，材料版本 7.2.6"}],
        }

    calls = []
    panel = ui.ComponentPreparationPanel(
        runtime(tmp_path), inspector=newer, preparer=lambda *a, **kw: calls.append(a)
    )
    qtbot.addWidget(panel)
    try:
        panel._add(["rs-visa"], replace=True)
        panel.prepare_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert not calls and not panel.install_button.isEnabled()
        assert "保留现有版本" in panel.details.toPlainText() and "8.0.0" in panel.details.toPlainText()
    finally:
        panel.shutdown()


def test_partial_runtime_is_prepared_as_a_set(qtbot, tmp_path):
    def inspect(*args, **kwargs):
        report = missing_components(*args, **kwargs)
        for item in report["items"]:
            if item["id"] == "kplusk-library-win":
                item["state"] = "ok"
        return report

    rt = runtime(tmp_path)
    calls = []

    def prepare(ids, **kw):
        calls.append((set(ids), kw["satisfied"], rt.active))
        return {"passed": False, "message": "需重启后复查"}

    panel = ui.ComponentPreparationPanel(rt, inspector=inspect, preparer=prepare)
    qtbot.addWidget(panel)
    try:
        panel._add(["kplusk-python-wrapper"], replace=True)
        panel.prepare_button.click()
        qtbot.waitUntil(panel.prepare_button.isEnabled)
        assert calls == [({"kplusk-library-win", "kplusk-python-wrapper"}, set(), True)]
        assert "重启后复查" in panel.status.text() and not rt.active
    finally:
        panel.shutdown()
