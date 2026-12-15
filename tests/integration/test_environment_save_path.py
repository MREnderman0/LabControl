"""Keep recording destinations independent of the inventory health check."""

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QPushButton

from lab_control.application.runtime import ApplicationRuntime
from lab_control.deployment.environment import inspect_environment
from lab_control.storage.repository import Repository
from lab_control.ui.real_window import RealWindow


@pytest.fixture(autouse=True)
def offline_checks(monkeypatch):
    # Exercise real creation, writes and fsync without depending on space left on the CI host.
    monkeypatch.setattr(
        "lab_control.deployment.environment.shutil",
        SimpleNamespace(disk_usage=lambda _path: SimpleNamespace(free=10 * 1024**3)),
    )
    monkeypatch.setattr(
        "lab_control.deployment.windows.inspect_vc_runtime",
        lambda: {"vc_runtime": {"Installed": 1, "Version": "v99.0.0.0"}},
    )
    monkeypatch.setattr(
        "lab_control.deployment.windows.inspect_windows", lambda *a, **k: pytest.fail("full inspection")
    )


@pytest.mark.parametrize("batch", [False, True])
def test_quick_check_and_prepare_respect_disconnected_custom_root(tmp_path, batch):
    with closing(Repository(tmp_path / "inventory")) as repo:
        target = repo.set_data_root(tmp_path / "自定义记录")
        context = repo.new_save_context(
            "general", "continuous", device_id="fixture", batch=repo.new_batch_context() if batch else None
        )
        assert context.root == target and not context.folder.exists()
        parked = target.rename(tmp_path / "暂时移走")
        assert repo.data_root == target
        report = inspect_environment(repo.root, data_root=repo.data_root, scope="quick")
        rows = {item["id"]: item for item in report["items"]}
        assert rows["storage"]["state"] == "missing" and rows["storage"]["path"] == str(target)
        assert str(target) in rows["storage"]["reason"]
        assert rows["inventory-storage"]["state"] == "ok"
        assert rows["inventory-storage"]["path"] == str(repo.root)
        assert "storage" in {item["id"] for item in report["repair_plan"]["actions"]}
        assert not target.exists()
        with pytest.raises(OSError, match="采集保存位置不可用"):
            context.prepare()
        with pytest.raises(OSError, match="采集保存位置不可用"):
            repo.create_recording(context=context)
        assert not target.exists() and not (repo.root / "data").exists()
        parked.rename(target)
        folder = context.prepare()
        assert folder.is_relative_to(target)
        assert (folder / "_raw/recording.json").is_file()


def test_first_record_can_create_default_data_directory(tmp_path):
    with closing(Repository(tmp_path / "inventory")) as repo:
        target = repo.data_root
        assert not target.exists()
        report = inspect_environment(repo.root, data_root=target, scope="quick")
        storage = next(item for item in report["items"] if item["id"] == "storage")
        assert storage["state"] == "ok" and "上级目录" in storage["reason"]
        assert not target.exists()
        folder = repo.new_save_context("general", "continuous").prepare()
        assert folder.is_relative_to(target) and folder.is_dir()


def test_environment_action_opens_storage_and_rechecks_new_directory(qtbot, tmp_path):
    runtime = ApplicationRuntime(root=tmp_path, hardware=False)
    custom = tmp_path / "模拟采集"
    target = runtime.repository.set_data_root(custom)
    target.rename(custom / "移走")
    window = RealWindow(runtime)
    qtbot.addWidget(window)
    try:
        window.show()
        window.navigate("系统设置")
        panel = window.environment_panel
        with qtbot.waitSignal(panel.report_changed, timeout=5000):
            panel.quick_button.click()
        assert panel.report["scope"] == "quick" and panel.report["data_root"] == str(target)
        assert "更换保存位置" in panel.status.text()
        action = next(b for b in panel.findChildren(QPushButton) if b.text() == "更换保存位置")
        action.click()
        directory = window.storage_panel.directory
        assert directory.selectedText() == str(custom)
        replacement = tmp_path / "新目录"
        directory.setText(str(replacement))
        with qtbot.waitSignal(panel.report_changed, timeout=5000):
            window.storage_panel.save_button.click()
        assert Path(panel.report["data_root"]) == runtime.repository.data_root == replacement / "simulation"
        storage = next(row for row in panel.report["items"] if row["id"] == "storage")
        assert storage["state"] == "ok" and not target.exists()
    finally:
        window.close()
        qtbot.waitUntil(lambda: window.closing, timeout=5000)
        runtime.close()
