"""Tiny offline archives exercise runtime placement without loading any vendor DLL."""

import hashlib
import sys
import zipfile
from pathlib import Path

import pytest

from lab_control.deployment import materials
from lab_control.domain.instruments import DeviceError
from lab_control.instruments.devices.kplusk_fxe import adapter

LIBRARY = "kplusk-library-win"
WRAPPER = "kplusk-python-wrapper"


@pytest.fixture
def runtime_set(tmp_path, monkeypatch):
    user = tmp_path / "user"
    shared = tmp_path / "shared"
    first = user / "tools/kplusk/runtime"
    second = shared / "tools/kplusk/runtime"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    manifest = materials.load_manifest()
    catalog = {c["id"]: c for c in manifest["components"] if c["id"] in (LIBRARY, WRAPPER)}
    for key, component in catalog.items():
        archive = second.parent / component["filename"]
        with zipfile.ZipFile(archive, "w") as payload:
            for item in component["archive_members"]:
                content = b"fixture_version = 2\n"
                item.update(size=len(content), sha256=hashlib.sha256(content).hexdigest())
                payload.writestr(item["member"], content)
                if item["member"] in component["detection"]["runtime_files"]:
                    path = (first if key == WRAPPER else second) / item["member"]
                    path.write_bytes(content)
        component.update(size=archive.stat().st_size, sha256=hashlib.sha256(archive.read_bytes()).hexdigest())
    monkeypatch.setattr(materials, "load_manifest", lambda: manifest)
    monkeypatch.setattr(materials, "user_cache", lambda: user)
    monkeypatch.setattr(adapter, "runtime_directories", lambda: (first, second))
    monkeypatch.setattr(adapter, "_loaded_runtime", None)
    monkeypatch.setattr(materials, "download_file", lambda *a: pytest.fail("unexpected download"))
    monkeypatch.delitem(sys.modules, "kklib", raising=False)
    try:
        yield first, second, shared, catalog
    finally:
        sys.modules.pop("kklib", None)


def test_split_cache_repairs_one_complete_runtime_with_no_download(runtime_set):
    first, _, shared, catalog = runtime_set
    assert not adapter._runtime_candidates()
    assert adapter.inspect_component(catalog[LIBRARY])[0] == "ok"
    assert adapter.inspect_component(catalog[WRAPPER])[0] == "unknown"
    assert materials.preparation_needed([WRAPPER], {LIBRARY}) == [LIBRARY, WRAPPER]
    result = materials.prepare_components([WRAPPER], satisfied={LIBRARY}, caches=(shared,), download=False)
    assert result["passed"], result
    assert [item["id"] for item in result["items"]] == [LIBRARY, WRAPPER]
    assert adapter._runtime_candidates() == (first,)
    assert all(adapter.inspect_component(c)[0] == "ok" for c in catalog.values())
    assert materials.preparation_needed([WRAPPER], {WRAPPER, LIBRARY}) == []


def test_earlier_damaged_runtime_is_reported_even_after_user_cache_was_prepared(runtime_set, monkeypatch):
    first, second, shared, _ = runtime_set
    (second / "kklib.py").write_bytes(b"broken")
    monkeypatch.setattr(adapter, "runtime_directories", lambda: (second, first))
    result = materials.prepare_components([WRAPPER], caches=(shared,), download=False)
    assert not result["passed"] and str(second) in result["message"]
    assert all(row["state"] == "prepared" for row in result["items"])


def test_loaded_wrapper_change_requires_restart_without_reloading_runtime(runtime_set):
    first, _, shared, catalog = runtime_set
    assert materials.prepare_components([WRAPPER], caches=(shared,), download=False)["passed"]
    (first / "kklib.py").write_text("fixture_version = 100\n", encoding="utf-8")
    with adapter._official_module() as module:
        assert Path(module.__file__).parent == first
        assert module.fixture_version == 100
    result = materials.prepare_components([WRAPPER], caches=(shared,), download=False)
    assert not result["passed"] and "重新启动" in result["message"]
    state, reason = adapter.inspect_component(catalog[WRAPPER])
    assert state == "unknown" and "重新启动" in reason
    with pytest.raises(DeviceError, match="重新启动"):
        with adapter._official_module():
            pytest.fail("should not reuse a stale module")
