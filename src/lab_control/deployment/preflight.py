"""Diagnostic bootstrap. Reporting must work before importing Qt, NumPy or any device code."""

from __future__ import annotations

import importlib.metadata
import json
import os
import sys
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path


def _project_version() -> str:
    """Use a version independent of importlib.metadata whenever a manifest is available."""
    if getattr(sys, "frozen", False):
        release = Path(__file__).with_name("release-manifest.json")
        value = json.loads(release.read_text(encoding="utf-8"))["software_version"]
    else:
        source = Path(__file__).resolve().parents[2]
        if source.name != "src":
            # A standalone wheel need not have the repository's pyproject.toml.
            from lab_control import __version__

            return __version__
        path = source.parent / "pyproject.toml"
        value = tomllib.loads(path.read_text(encoding="utf-8-sig"))["project"]["version"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("项目版本为空或无效")
    return value


def project_metadata() -> dict:
    """Check the installed project, independently of the startup display fallback."""
    row: dict = {
        "key": "python:labcontrol",
        "title": "LabControl 项目版本",
        "version": None,
        "required": True,
        "action": (
            "请从同版本安装包恢复完整程序目录，再运行 --deployment-check。"
            if getattr(sys, "frozen", False)
            else "请在项目根目录运行 scripts/setup-dev.ps1 重新登记当前项目，然后用 .venv-dev 中的 Python 重新执行部署自检。"
        ),
    }
    try:
        expected = row["expected_version"] = _project_version()
        # An editable checkout can expose an old .egg-info left by a wheel build.
        # It must not stand in for the actual installation's .dist-info/METADATA.
        versions = {
            dist.version
            for dist in importlib.metadata.distributions(name="labcontrol")
            if dist.read_text("METADATA") and (dist.name or "").lower() == "labcontrol"
        }
        if not versions:
            raise importlib.metadata.PackageNotFoundError("labcontrol")
        active = row["version"] = importlib.metadata.version("labcontrol")
        row["installed_versions"] = sorted(str(v or "版本未知") for v in versions)
        if versions == {expected} and active == expected:
            row.update(state="ok", reason=f"已登记 labcontrol {active}，与当前程序版本一致。")
        else:
            registered = "、".join(row["installed_versions"])
            row.update(
                state="incompatible",
                reason=f"当前程序要求 {expected}，已登记 {registered}，实际读取 {active or '版本未知'}。请核对项目安装环境。",
            )
    except importlib.metadata.PackageNotFoundError:
        reason = f"未找到 labcontrol 的安装信息，当前程序要求 {row.get('expected_version', '未知版本')}。"
        try:
            legacy = importlib.metadata.version("tf-labcontrol-shell")
        except (importlib.metadata.PackageNotFoundError, OSError, ValueError, KeyError):
            legacy = None
        if legacy:
            reason += f"检测到旧包 tf-labcontrol-shell {legacy}，仍需登记当前项目。"
        row.update(state="missing", reason=reason)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        row.update(state="error", reason=f"无法核对 LabControl 版本信息。{exc}")
    return row


def export_report(report: dict, path: Path) -> None:
    """Atomically export an explicitly chosen report. No repair is performed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".environment-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def check_core() -> list[dict]:
    """Import just the desktop prerequisites before loading the full diagnostic service."""
    items = []
    for name, module in (
        ("numpy", "numpy"),
        ("PySide6", "PySide6.QtWidgets"),
        ("PyVISA", "pyvisa"),
        ("pyserial", "serial"),
        ("pyqtgraph", "pyqtgraph"),
    ):
        version = None
        try:
            version = importlib.metadata.version(name)
            __import__(module)
        except Exception as exc:
            items.append(
                {
                    "id": "python:" + name,
                    "title": name,
                    "version": version,
                    "module": module,
                    "state": "missing"
                    if isinstance(exc, importlib.metadata.PackageNotFoundError)
                    else "error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "reason": f"{name} {version or '版本未知'} 无法加载：{exc}",
                }
            )
    return items


def failure_report(items: list[dict], *, error: str = "") -> dict:
    """Keep the inspection incomplete even when importing the complete report service failed."""
    repair = (
        "请使用同版本安装包恢复完整程序目录，再运行 --deployment-check。"
        if getattr(sys, "frozen", False)
        else "请运行 scripts/setup-dev.ps1 按锁定版本修复开发环境，然后重新检查。"
    )
    for item in items:
        item.update(affected=[], required=True)
        item.setdefault("action", repair)
    return {
        "schema_version": 1,
        "kind": "environment_inspection",
        "timestamp": datetime.now(UTC).isoformat(),
        "executable": sys.executable,
        "frozen": bool(getattr(sys, "frozen", False)),
        "state": "error",
        "error": error or "；".join(row["reason"] for row in items),
        "passed": False,
        "hardware_accessed": False,
        "settings_changed": False,
        "executor_available": False,
        "items": items,
        "repair_plan": {
            "schema_version": 1,
            "kind": "repair_plan",
            "inspection_complete": False,
            "executed": False,
            "executor_available": False,
            "notice": repair if items else error,
            "actions": [{**row, "state": "needs_verification"} for row in items],
        },
    }


def startup_failure(exc: Exception) -> int:
    """Fallback for a windowless executable whose GUI dependencies cannot be imported."""
    report = failure_report(check_core(), error=f"{type(exc).__name__}: {exc}")
    text = f"LabControl 无法启动。\n{report['error']}\n"
    if report["items"]:
        text += report["repair_plan"]["notice"] + "\n"
    try:
        from lab_control.storage.runtime import runtime_home

        path = runtime_home() / "maintenance/startup-error.json"
        export_report(report, path)
        text += f"报告已保存到 {path}"
    except Exception as error:
        text += f"无法保存报告：{error}"
    if sys.stderr is not None:
        print(text, file=sys.stderr)
    elif sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, "LabControl 启动失败", 0x10)
    return 2
