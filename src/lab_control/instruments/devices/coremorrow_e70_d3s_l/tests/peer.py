"""Stateful wire peer seeded from sanitized instrument replies."""

import json
from pathlib import Path

from lab_control.domain.instruments import DeviceError
from lab_control.instruments.common.coremorrow import build_frame, parse_frame
from lab_control.instruments.devices.coremorrow_e70_d3s_l.protocol import encode_numeric, numeric


class Peer:
    def __init__(self):
        data = json.loads((Path(__file__).parent / "fixtures/readonly.json").read_text(encoding="utf-8"))
        self.replies = {(r["b3"], r["channel"]): bytes.fromhex(r["payload"]) for r in data["queries"]}
        self.writes = []
        self.reads = []
        self.fail_write = False
        self.fail_read_after_write = False
        self.ignore_write = False
        self.closed = False

    def open(self):
        self.closed = False

    def close(self):
        self.closed = True

    def query_frame(self, raw):
        frame = parse_frame(raw)
        self.reads.append(raw)
        if self.closed or (self.writes and self.fail_read_after_write):
            raise DeviceError("peer disconnected", "disconnected")
        channel = frame.payload[0] if frame.payload else None
        payload = self.replies[(frame.command_b3, channel)]
        return build_frame(frame.address, frame.command_b3, payload=payload)

    def write_frame(self, raw):
        self.writes.append(raw)
        if self.fail_write:
            raise DeviceError("write timed out", "timeout")
        if self.ignore_write:
            return
        f = parse_frame(raw)
        ch = f.payload[0]
        if f.command_b3 == 18:
            self.replies[(19, ch)] = f.payload
        elif f.command_b3 in {0, 1}:
            self.replies[(6 if f.command_b3 == 1 else 5, ch)] = bytes((ch,)) + encode_numeric(
                numeric(f.payload[1:])
            )
        else:
            raise AssertionError(f"Unexpected write command {f.command_b3}")
