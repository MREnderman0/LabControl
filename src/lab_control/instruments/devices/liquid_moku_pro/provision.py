"""Resolve one official Moku:Pro instrument package for the running platform."""

import hashlib
import json
import os
import tarfile
from io import BufferedReader
from pathlib import Path
from typing import cast

from lab_control.domain.instruments import DeviceError

INSTRUMENTS = {
    "oscilloscope": (1, "li:os"),
    "spectrum_analyzer": (2, "li:sa"),
    "signal_generator": (4, "li:wg"),
}


def deploy(api, role, group, slot):
    number, item_id = INSTRUMENTS[role]
    name = f"04-{number:03}-{slot - 1:02}"
    api.call(
        "POST",
        "moku/instrument_supported",
        {"num_slots": 4, "instrument_id": number, "slot_idx": slot - 1},
    )
    ensure_image(api, name, item_id, slot - 1)
    # This is the SDK's slot-specific deployment entry point. Only address a still-empty slot.
    names = api.call("GET", "mim/get_instruments")
    if not isinstance(names, list) or len(names) != 4 or names[slot - 1] != "":
        raise DeviceError("仪器配置已改变，请重新选择功能")
    api.call("GET", f"slot{slot}/{group}")


def prepare_platform(api):
    ensure_image(api, "04-000", "li:platform_4", None)
    for slot_index in range(4):
        ensure_image(api, f"04-000-{slot_index:02}", "li:empty", slot_index)


def ensure_image(api, name, item_id, slot_index):
    build = api.call("GET", "moku/describe")["instruments_build"]
    if not str(build).isdecimal():
        raise DeviceError("仪器返回的功能包版本无效")
    root = Path(os.environ.get("ProgramFiles", "")) / "Liquid Instruments/Moku/Binaries/instruments"
    folder = root / str(build) / "mokupro"
    filename = name + ".mokuinst"
    installed = api.call("GET", "v2/bitstreams")
    checksums = {r["filename"]: r["sha256"] for r in installed}
    package = folder / filename
    if package.is_file():
        manifest = json.loads((folder / "_manifest.json").read_text(encoding="utf-8-sig"))
        digest = manifest["bitstreams"][filename]
        if checksums.get(name) != digest:
            with tarfile.open(package, "r") as archive:
                manifest_file = archive.extractfile("MANIFEST")
                if manifest_file is None:
                    raise DeviceError(f"厂商功能包清单无效：{filename}")
                item = json.load(manifest_file)["items"][0]
                payload = archive.extractfile(name)
                if (
                    payload is None
                    or item["_id"] != item_id
                    or (slot_index is not None and item.get("slot") != slot_index)
                    or str(item["version"]) != str(build)
                    or item["sha256"] != digest
                    or hashlib.file_digest(cast(BufferedReader, payload), "sha256").hexdigest() != digest
                ):
                    raise DeviceError(f"厂商功能包校验失败：{filename}")
            api.call("POST", f"bitstreams/upload/{filename}", package.read_bytes())
            installed = api.call("GET", "v2/bitstreams")
            if not any(r["filename"] == name and r["sha256"] == digest for r in installed):
                raise DeviceError(f"设备未确认安装功能包 {filename}")
    elif name not in checksums:
        raise DeviceError(f"缺少 Moku:Pro 功能包 {package}")
