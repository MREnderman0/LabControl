"""Inspect old checkout-local pytest batches. Nothing changes without an explicit action."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKER = ".labcontrol-pytest.json"
BATCH = re.compile(r"p[a-z0-9_]{8}")
TEST = re.compile(r"t[0-9]+")
PROTECTED_NAMES = {
    "hardware-tests",
    "hardware.lock",
    "data",
    "logs",
    "recordings",
    "reports",
    "agent-frame-artifacts",
    "recording.json",
    "results.json",
    "summary.json",
    "communication.jsonl",
    "assets",
    "calibration",
}
PROTECTED_SUFFIXES = {
    ".db",
    ".csv",
    ".tsv",
    ".xlsx",
    ".xls",
    ".h5",
    ".hdf5",
    ".npz",
    ".npy",
    ".mat",
    ".raw",
    ".bin",
    ".log",
    ".jsonl",
    ".key",
    ".pem",
    ".pfx",
    ".zip",
    ".7z",
    ".tar",
    ".gz",
    ".tdms",
}


def safe_directory(path: Path, parent: Path) -> bool:
    return (
        not path.is_symlink()
        and not path.is_junction()
        and path.resolve().parent == parent
        and (not path.exists() or path.is_dir())
    )


def inspect_batch(batch: Path, cutoff: float) -> dict:
    """Default to retention for ambiguous ownership, recent changes, links and data."""
    row = {"batch": batch.name, "action": "keep"}
    temp = ROOT / ".temp"
    if (
        not BATCH.fullmatch(batch.name)
        or batch.parent != temp
        or not safe_directory(temp, ROOT)
        or not safe_directory(batch, temp)
        or not batch.is_dir()
    ):
        return {**row, "reason": "unsafe_path"}
    if batch.stat().st_mtime >= cutoff:
        return {**row, "reason": "recent"}
    pending = [batch]
    marked = False
    tests = total = files = 0
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as items:
            for item in items:
                info = item.stat(follow_symlinks=False)
                if (
                    stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    return {**row, "reason": "linked_entry"}
                directory = stat.S_ISDIR(info.st_mode)
                if not directory and not stat.S_ISREG(info.st_mode):
                    return {**row, "reason": "special_file"}
                if info.st_mtime >= cutoff:
                    return {**row, "reason": "recent"}
                if folder == batch:
                    if item.name == MARKER and not directory and info.st_size <= 1024:
                        marker = json.loads(Path(item.path).read_text("utf-8"))
                        if marker != {
                            "schema": 1,
                            "kind": "labcontrol-pytest",
                            "batch": batch.name,
                            "status": "passed",
                        }:
                            return {**row, "reason": "failed_or_unknown_marker"}
                        marked = True
                        continue
                    if not directory or not TEST.fullmatch(item.name):
                        return {**row, "reason": "unexpected_batch_content"}
                    tests += 1
                name = item.name.casefold()
                if (
                    name in PROTECTED_NAMES
                    or ".sqlite" in name
                    or os.path.splitext(name)[1] in PROTECTED_SUFFIXES
                ):
                    return {**row, "reason": "possible_data"}
                if directory:
                    pending.append(Path(item.path))
                else:
                    total += info.st_size
                    files += 1
    if not tests:
        return {**row, "reason": "empty"}
    return {
        "batch": batch.name,
        "action": "purge_passed" if marked else "archive",
        "tests": tests,
        "files": files,
        "bytes": total,
    }


def review(*, days: int, action: str = "dry_run", batches=()) -> dict:
    if days < 1 or action not in {"dry_run", "archive", "purge_passed"}:
        raise ValueError("Invalid retention or action")
    temp = ROOT / ".temp"
    if not safe_directory(temp, ROOT):
        raise ValueError("Unsafe checkout .temp directory")
    archive = temp / "pytest-archive"
    cutoff = time.time() - days * 86400
    rows, changed = [], []
    for batch in sorted(temp.iterdir()) if temp.is_dir() else ():
        if not BATCH.fullmatch(batch.name) or (batches and batch.name not in batches):
            continue
        try:
            row = inspect_batch(batch, cutoff)
            if row["action"] == action:
                if inspect_batch(batch, cutoff) != row:
                    raise ValueError("Batch changed since inspection")
                if action == "archive":
                    if not safe_directory(archive, temp):
                        raise ValueError("Unsafe archive directory")
                    archive.mkdir(exist_ok=True)
                    destination = archive / batch.name
                    if destination.exists() or not safe_directory(destination, archive):
                        raise ValueError("Unsafe or existing archive destination")
                    batch.rename(destination)
                elif action == "purge_passed":
                    shutil.rmtree(batch)
                changed.append(batch.name)
        except (OSError, ValueError) as exc:
            row = {
                "batch": batch.name,
                "action": "keep",
                "reason": "inspection_or_action_error",
                "error": str(exc),
            }
        rows.append(row)
    return {
        "mode": action,
        "days": days,
        "counts": dict(Counter(row.get("reason", row["action"]) for row in rows)),
        "changed": changed,
        "batches": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days", type=int, default=14, help="Minimum age of every entry in days (default 14)"
    )
    parser.add_argument("--batch", action="append", default=[], help="Restrict to a named batch; repeatable")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--dry-run", action="store_true", help="Only report candidates (default)")
    actions.add_argument(
        "--archive", action="store_true", help="Move eligible unmarked batches into .temp/pytest-archive"
    )
    actions.add_argument("--purge-passed", action="store_true", help="Delete only marked, successful batches")
    options = parser.parse_args()
    if options.days < 1 or any(not BATCH.fullmatch(name) for name in options.batch):
        parser.error("Use a positive retention and exact pytest batch names")
    action = "archive" if options.archive else "purge_passed" if options.purge_passed else "dry_run"
    result = review(days=options.days, action=action, batches=options.batch)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int("inspection_or_action_error" in result["counts"])


if __name__ == "__main__":
    raise SystemExit(main())
