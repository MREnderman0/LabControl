"""Recording-time build evidence, independent of the later analysis environment."""

import hashlib
import json
import platform
import sys
from functools import lru_cache
from pathlib import Path

from lab_control import __version__


def source_sha256(root: Path) -> str:
    """Use the same input set and ordering in source and frozen builds."""
    digest = hashlib.sha256()
    paths = (
        p.relative_to(root) for p in root.rglob("*") if p.suffix in {".py", ".qss", ".svg", ".ico", ".ps1"}
    )
    for relative in sorted(paths, key=lambda p: p.as_posix()):
        if {"tests", "hardware", "__pycache__"}.intersection(relative.parts):
            continue
        digest.update(relative.as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256((root / relative).read_bytes()).digest())
    return digest.hexdigest()


@lru_cache(maxsize=1)
def acquisition_build() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    build = {"software_version": __version__, "python": platform.python_version()}
    try:
        if getattr(sys, "frozen", False):
            data = json.loads((root / "deployment/release-manifest.json").read_text(encoding="utf-8"))
            build["source_sha256"] = data["source_sha256"]
        else:
            # Hash once per runtime. This identifies uncommitted source edits too.
            build["source_sha256"] = source_sha256(root)
    except (OSError, KeyError, TypeError, ValueError):
        # Older distributions may not include a build digest.
        build["source_sha256"] = ""
    return build
