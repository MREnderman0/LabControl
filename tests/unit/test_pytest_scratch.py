"""Simulate maintenance in an isolated checkout. Record move/delete calls without performing them."""

import os
import runpy
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    entry = runpy.run_path(str(ROOT / "scripts/pytest_scratch.py"))
    review = entry["review"]
    monkeypatch.setitem(review.__globals__, "ROOT", tmp_path)
    hooks = runpy.run_path(str(ROOT / "conftest.py"))
    monkeypatch.setitem(hooks["pytest_configure"].__globals__, "__file__", str(tmp_path / "conftest.py"))
    moved, removed = [], []
    monkeypatch.setattr(Path, "rename", lambda source, target: moved.append((source, target)))
    monkeypatch.setattr(shutil, "rmtree", lambda path: removed.append(path))

    def make(status=None):
        config = SimpleNamespace(option=SimpleNamespace(basetemp=None, collectonly=False))
        hooks["pytest_configure"](config)
        batch = Path(config.option.basetemp)
        (batch / "t0").mkdir()
        if status is not None:
            hooks["pytest_sessionfinish"](SimpleNamespace(config=config), status)
        return batch

    return SimpleNamespace(
        make=make, review=review, moved=moved, removed=removed, hooks=hooks, temp=tmp_path / ".temp"
    )


def age(batch):
    earlier = time.time() - 30 * 86400
    for path in [batch, *batch.rglob("*")]:
        os.utime(path, (earlier, earlier))


def test_legacy_batches_can_only_be_archived_and_only_successes_can_be_purged(scratch):
    legacy = scratch.make()
    passed = scratch.make(0)
    failed = scratch.make(1)
    for path in (legacy, passed, failed):
        age(path)
    preview = scratch.review(days=14)
    assert preview["counts"] == {"archive": 1, "purge_passed": 1, "failed_or_unknown_marker": 1}
    assert preview["changed"] == scratch.moved == scratch.removed == []
    assert not (scratch.temp / "pytest-archive").exists()
    scratch.review(days=14, action="archive")
    assert scratch.moved == [(legacy, scratch.temp / "pytest-archive" / legacy.name)]
    scratch.review(days=14, action="purge_passed")
    assert scratch.removed == [passed]


@pytest.mark.parametrize(
    "entry",
    ["other", "t1/not-a-directory", "t0/recording.json", "t0/data", "t0/INDEX.SQLITE3-wal", "t0/run.csv"],
)
def test_ambiguous_or_sensitive_data_always_retained(scratch, entry):
    path = scratch.make(0)
    file = path / entry
    if entry.startswith("t1/"):
        file = path / "t1"
    file.touch()
    age(path)
    assert not scratch.review(days=14, action="purge_passed")["changed"]
    assert not scratch.review(days=14, action="archive")["changed"]
    assert not scratch.removed and not scratch.moved


def test_named_scope_recent_edits_archive_conflicts_and_linked_paths_are_retained(scratch, monkeypatch):
    recent, other = scratch.make(), scratch.make()
    age(recent)
    age(other)
    (recent / "t0/note.txt").touch()
    assert scratch.review(days=14, batches=[recent.name])["counts"] == {"recent": 1}
    (scratch.temp / "pytest-archive" / other.name).mkdir(parents=True)
    assert not scratch.review(days=14, action="archive")["changed"]
    monkeypatch.setattr(Path, "is_junction", lambda path: path == other)
    assert scratch.review(days=14, batches=[other.name])["counts"] == {"unsafe_path": 1}
    monkeypatch.setattr(Path, "is_junction", lambda path: path == scratch.temp)
    with pytest.raises(ValueError, match="Unsafe checkout"):
        scratch.review(days=14, action="purge_passed")
    assert not scratch.removed and not scratch.moved


def test_explicit_basetemp_never_gets_a_success_marker(scratch):
    scratch.temp.mkdir()
    config = SimpleNamespace(option=SimpleNamespace(basetemp=str(scratch.temp), collectonly=False))
    scratch.hooks["pytest_configure"](config)
    scratch.hooks["pytest_sessionfinish"](SimpleNamespace(config=config), 0)
    assert not list(scratch.temp.iterdir())
