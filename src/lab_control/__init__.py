"""LabControl desktop workstation."""

from importlib.metadata import PackageNotFoundError, version


def _display_version() -> str:
    """Allow the diagnostics entry point to run even if the installation is incomplete."""
    import json
    import sys
    import tomllib
    from pathlib import Path

    try:
        if getattr(sys, "frozen", False):
            release = Path(__file__).with_name("deployment") / "release-manifest.json"
            value = json.loads(release.read_text(encoding="utf-8"))["software_version"]
        else:
            project = Path(__file__).resolve().parents[2] / "pyproject.toml"
            value = tomllib.loads(project.read_text(encoding="utf-8-sig"))["project"]["version"]
        return value if isinstance(value, str) and value.strip() else "unknown"
    except (OSError, ValueError, TypeError, KeyError):
        return "unknown"


try:
    __version__ = version("labcontrol") or _display_version()
except (PackageNotFoundError, OSError, ValueError, KeyError):
    __version__ = _display_version()
