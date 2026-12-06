"""Formal session acceptance; read-only unless --tiny-roundtrip is explicit."""

from __future__ import annotations

import argparse
import json
import platform
import re
from datetime import datetime
from pathlib import Path
from typing import cast

from lab_control.application.runtime import ApplicationRuntime
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import jsonable, utc_now
from lab_control.instruments.registry import create_adapter
from lab_control.storage.hardware_records import atomic_json, digest
from lab_control.storage.repository import application_home

from ..adapter import E70Adapter
from ..profile import ADAPTER_ID, MODEL
from .records import publish_report
from .roundtrip import run_roundtrip


class Trace:
    def __init__(self, inner, path):
        self.inner, self.path = inner, path

    def record(self, **data):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": utc_now(), **data}, ensure_ascii=False) + "\n")

    def query_frame(self, packet):
        self.record(direction="tx", kind="read", frame=packet.hex(" "))
        try:
            reply = self.inner.query_frame(packet)
            self.record(direction="rx", frame=reply.hex(" "))
            return reply
        except Exception as exc:
            self.record(direction="error", error=str(exc))
            raise

    def write_frame(self, packet):
        self.record(direction="tx", kind="write", frame=packet.hex(" "))
        try:
            self.inner.write_frame(packet)
        except Exception as exc:
            self.record(direction="error", error=str(exc))
            raise


def run(resource, asset, tiny=False, *, increment_mrad=0.001):
    if not re.fullmatch(r"COM[1-9][0-9]*", resource, re.I) or not re.fullmatch(r"[A-Za-z0-9_.-]+", asset):
        raise ValueError("Specify one COM port and a safe manual asset identifier")
    folder = (
        application_home()
        / "hardware-tests"
        / asset
        / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-e70-acceptance")
    )
    folder.mkdir(parents=True, exist_ok=False)
    config = ConnectionConfig(resource.upper(), ADAPTER_ID, "serial", baud_rate=9600, timeout=3)
    stages = {
        k: {"status": "not_tested"}
        for k in (
            "enumeration",
            "identity",
            "compatibility_connection",
            "parameter_read",
            "parameter_write",
            "restoration",
            "reconnection",
            "loop_switch",
            "physical_output",
        )
    }
    stages["loop_switch"]["reason"] = "Bumpless mode transfer unverified; hardware modes remain unchanged"
    stages["physical_output"]["reason"] = "No independent optical/position measurement"
    report = {
        "adapter_id": ADAPTER_ID,
        "model": MODEL,
        "started_at": utc_now(),
        "config": jsonable(config),
        "resource": resource,
        "scope": f"CH1 +{increment_mrad:g} mrad then restore measured baseline"
        if tiny
        else "Read-only identity/configuration/feedback",
        "environment": {"python": platform.python_version(), "platform": platform.platform()},
        "source_sha256": {
            str(p.relative_to(Path(__file__).parents[1])): digest(p)
            for p in Path(__file__).parents[1].rglob("*.py")
        },
        "stages": stages,
        "notes": ["Instrument serial and exact S37 submodel remain unconfirmed"],
    }
    runtime = None
    key = "e70-acceptance:" + asset
    phase = "enumeration"

    def save():
        atomic_json(folder / "results.json", report)

    save()
    try:
        from serial.tools.list_ports import comports

        ports = [
            {"device": p.device, "vid": p.vid, "pid": p.pid, "usb_serial": p.serial_number}
            for p in comports()
            if p.device.upper() == resource.upper()
        ]
        report["enumeration"] = ports
        if not ports:
            raise ValueError("Selected serial port is absent")
        stages[phase] = {"status": "passed"}
        phase = "compatibility_connection"
        runtime = ApplicationRuntime((config,), hardware=True)

        def factory(selected):
            if selected != config:
                raise ValueError("Acceptance can access only the selected resource")
            adapter = cast(E70Adapter, create_adapter(selected, runtime.visa))
            adapter.wire_transport = Trace(adapter.transport, folder / "communication.jsonl")
            return adapter

        runtime.sessions.factory = factory

        def connect():
            return runtime.sessions.connect(key, config, configure_acquisition=False).result(90)

        def call(op, arg=None):
            return runtime.sessions.submit(key, op, arg).result(90)

        def read_channel(ch):
            ops = ("loop_mode", "input_source", "measured_voltage") + (("measured_angle",) if ch < 3 else ())
            readings = call("read_settings", (ops, ch))
            return {r.operation: r.value for r in readings}

        def reconnect():
            runtime.sessions.disconnect(key, drain_reads=True)
            result = connect()
            stages["reconnection"] = {"status": "passed", "identity": jsonable(result)}

        report["identity"] = jsonable(connect())
        stages["identity"] = {
            "status": "passed",
            "reason": "Exact controller model and pairing verified; serial unknown",
        }
        stages[phase] = {"status": "passed"}
        phase = "parameter_read"
        report["before"] = {
            "status": jsonable(call("status")),
            "channels": {str(ch): read_channel(ch) for ch in (1, 2, 3)},
        }
        stages[phase] = {"status": "passed"}
        save()
        if tiny:
            phase = "parameter_write"

            def save_trip(evidence):
                report["roundtrip"] = evidence
                save()

            result = run_roundtrip(
                lambda: read_channel(1),
                lambda command: call("apply", command),
                reconnect,
                save_trip,
                increment_mrad=increment_mrad,
            )
            stages["parameter_write"] = result["write"]
            stages["restoration"] = result["restoration"]
        else:
            reconnect()
        phase = "parameter_read"
        report["final_snapshot"] = {
            "status": jsonable(call("status")),
            "channels": {str(ch): read_channel(ch) for ch in (1, 2, 3)},
        }
        report["final_state"] = "See final_snapshot; no mode changes requested"
    except Exception as exc:
        report["error"] = str(exc)
        stages[phase] = {"status": "blocked" if not runtime else "failed", "reason": str(exc)}
        report["final_state"] = "Unknown unless a final_snapshot was recorded"
    finally:
        if runtime:
            try:
                runtime.close()
            except Exception as exc:
                report["cleanup_error"] = str(exc)
        report["finished_at"] = utc_now()
        save()
        publish_report(folder)
    return folder


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource", required=True)
    parser.add_argument("--asset", required=True)
    parser.add_argument("--tiny-roundtrip", action="store_true")
    parser.add_argument(
        "--increment-mrad",
        type=float,
        choices=(0.001, 0.01),
        default=0.001,
        help="Explicit authorized CH1 increment; never increased automatically",
    )
    args = parser.parse_args()
    folder = run(args.resource, args.asset, args.tiny_roundtrip, increment_mrad=args.increment_mrad)
    print(folder)


if __name__ == "__main__":
    main()
