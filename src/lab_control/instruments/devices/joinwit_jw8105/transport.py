"""Model-owned transport framing for the JW8105 RS232 protocol."""

from __future__ import annotations

import time
from contextlib import nullcontext
from typing import Any

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError, Unsupported
from lab_control.transport.diagnostics import measured, synchronized
from lab_control.transport.streams import SerialTransport
from lab_control.transport.visa import VisaRuntime, VisaTransport

from .protocol import BAUD_RATE, read_framed


class Jw8105SerialTransport(SerialTransport):
    """115200 8N1 byte transport with length-delimited JW8105 frames."""

    _ready_at = 0.0

    def acquisition_timeout(self):
        # Fixed-size module replies use the configured serial deadline. Do not
        # reconfigure the PL2303 twice per frame or stretch a lost reply to 10s.
        return nullcontext()

    def __init__(self, port: str, timeout: float) -> None:
        try:
            import serial

            settings: dict[str, Any] = {
                "bytesize": serial.EIGHTBITS,
                "parity": serial.PARITY_NONE,
                "stopbits": serial.STOPBITS_ONE,
                "xonxoff": False,
                "rtscts": False,
                "dsrdtr": False,
            }
        except ImportError as exc:  # pragma: no cover - deployment diagnostic
            raise Unsupported(f"pyserial is required for JW8105: {exc}") from exc
        super().__init__(port, BAUD_RATE, timeout, b"", **settings)

    @synchronized
    @measured("query")
    def query_frame(self, payload: bytes) -> bytes:
        try:
            # Give the bridge and module time to turn around between requests.
            # No request, including a failed control, is ever replayed here.
            delay = self._ready_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.write(payload)
            frame = read_framed(self._read_exact)
            self._ready_at = time.monotonic() + 0.025
            return frame
        except DeviceError as exc:
            # A timed-out binary exchange leaves the byte boundary unknown.
            # Do not keep the serial handle open with a possibly poisoned
            # bridge buffer; the next operation must explicitly reconnect.
            if exc.code in {"timeout", "disconnected"}:
                self.close()
                if len(payload) >= 5:
                    raise DeviceError(
                        f"JW8105 模块 {payload[1]}，命令 0x{payload[3:5].hex()}，{exc}", exc.code
                    ) from exc
            raise


class Jw8105VisaTransport(VisaTransport):
    """VISA ASRL transport with explicit serial framing and raw reads."""

    def __init__(self, runtime: VisaRuntime, resource: str, timeout: float) -> None:
        super().__init__(runtime, resource, timeout, terminator="", baud_rate=BAUD_RATE)

    def open(self) -> None:
        super().open()
        try:
            from pyvisa.constants import ControlFlow, Parity, StopBits

            self.handle.data_bits = 8
            self.handle.parity = Parity.none
            self.handle.stop_bits = StopBits.one
            self.handle.flow_control = ControlFlow.none
            self.handle.read_termination = None
            self.handle.write_termination = None
        except Exception:
            self.close()
            raise

    @synchronized
    @measured("query")
    def query_frame(self, payload: bytes) -> bytes:
        try:
            self.write(payload)
            return read_framed(self._read_exact)
        except Exception as exc:
            # Raw VISA exact reads can raise VisaIOError; normalize them at the
            # transport boundary so shared recovery sees the same codes as serial.
            error = self._error(exc)
            if error.code in {"timeout", "disconnected"}:
                self.close()
            raise error from exc


def create_transport(config: ConnectionConfig, runtime: VisaRuntime):
    if config.transport == "serial":
        return Jw8105SerialTransport(config.resource, config.timeout)
    if config.transport == "visa":
        return Jw8105VisaTransport(runtime, config.resource, config.timeout)
    raise Unsupported("JW8105 requires transport=serial or transport=visa")
