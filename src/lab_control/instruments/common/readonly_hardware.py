"""Opt-in read-only model verification with per-asset records and process lease.

Model packages provide the definition and any additional query-only commands.
This module never discovers addresses, sends setting commands or resets errors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyvisa

from lab_control.application.config import ConnectionConfig, load_config
from lab_control.application.runtime import ApplicationRuntime
from lab_control.discovery.service import ConfiguredDiscoveryProvider
from lab_control.domain.frames import validate_recorded_batch
from lab_control.domain.instruments import (
    AcquisitionRequest,
    DeviceError,
    DeviceIdentity,
    MeasurementBatch,
    jsonable,
    utc_now,
)
from lab_control.instruments.base import ScpiAdapter
from lab_control.instruments.devices.definition import DeviceDefinition
from lab_control.instruments.registry import create_adapter
from lab_control.storage.repository import application_home
from lab_control.transport.base import Transport


class QueryOnlyTransport:
    def __init__(self, inner: Transport, allowed: set[str], log: Path):
        self.inner, self.allowed, self.log = inner, allowed, log
        self.resource = inner.resource

    def open(self) -> None:
        raise RuntimeError("The session owns opening this transport")

    def record(self, direction: str, value: str) -> None:
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"time": utc_now(), "direction": direction, "data": value}, ensure_ascii=False)
                + "\n"
            )

    def write(self, payload: bytes | str) -> None:
        if not isinstance(payload, str) or payload not in self.allowed:
            raise DeviceError("Read-only verification forbids this command", "unsupported")
        self.record("tx", payload)
        self.inner.write(payload)

    def read(self) -> bytes:
        try:
            response = self.inner.read()
        except Exception as exc:
            self.record("error", str(exc))
            raise
        self.record("rx", response.decode("ascii", errors="backslashreplace"))
        return response

    def query(self, payload: bytes | str) -> bytes:
        self.write(payload)
        return self.read()

    def close(self) -> None:
        self.inner.close()


class BinaryQueryOnlyTransport(QueryOnlyTransport):
    """Preserve the real transport's bounded reader and the exact reply for offline checks."""

    def query_binary(self, payload: bytes | str, max_bytes: int) -> bytes:
        if not isinstance(payload, str) or payload not in self.allowed:
            raise DeviceError("Read-only verification forbids this command", "unsupported")
        self.record("tx", payload)
        try:
            raw = self.inner.query_binary(payload, max_bytes)  # type: ignore[attr-defined]
        except Exception as exc:
            self.record("error", str(exc))
            raise
        digest = hashlib.sha256(raw).hexdigest()
        name = f"reply-{digest}.bin"
        (self.log.parent / name).write_bytes(raw)
        self.record("rx", f"{len(raw)} bytes, sha256={digest}, file={name}")
        return raw


def record_trace(batch: MeasurementBatch, folder: Path) -> list[dict[str, Any]]:
    from lab_control.storage.recording import SegmentWriter, read_frames

    validate_recorded_batch(batch)
    writer = SegmentWriter(folder / "trace")
    try:
        segment = writer.append(1, batch)
    finally:
        writer.close()
    (saved,) = read_frames(Path(segment).resolve())
    traces = []
    for sample, stored in zip(batch.measurements, saved["measurements"], strict=True):
        y = np.asarray(sample.values)
        x = None if sample.axis is None else np.asarray(sample.axis)
        if x is None:
            axis_matches = stored["axis"] is None and y.size == 1
        else:
            axis_matches = (
                x.ndim == 1
                and x.size == y.size
                and bool(np.isfinite(x).all())
                and np.array_equal(stored["axis"], x)
            )
        if not (
            y.ndim == 1
            and y.size > 0
            and np.isfinite(y).all()
            and axis_matches
            and np.array_equal(stored["values"], y)
            and stored["unit"] == sample.unit
            and stored["channel"] == sample.channel
            and stored["quantity"] == sample.quantity
            and stored["axis_unit"] == sample.axis_unit
        ):
            raise DeviceError("Recorded sample does not match the instrument frame", "readback_mismatch")
        traces.append(
            dict(
                channel=sample.channel,
                quantity=sample.quantity,
                points=int(y.size),
                axis_unit=sample.axis_unit,
                x_first=float(x[0]) if x is not None else None,
                x_last=float(x[-1]) if x is not None else None,
                unit=sample.unit,
                minimum=float(y.min()),
                maximum=float(y.max()),
                segment=str(Path(segment).relative_to(folder)),
            )
        )
    return traces


def verify(
    definition: DeviceDefinition,
    config: ConnectionConfig,
    folder: Path,
    extra_queries: tuple[str, ...] = (),
    *,
    expected_model: str = "",
    capture_request: Callable[[ScpiAdapter], AcquisitionRequest] | None = None,
    audit_transport: type[QueryOnlyTransport] = QueryOnlyTransport,
    root: Path | None = None,
    input_condition: str = "",
    duration: float = 60,
) -> dict[str, Any]:
    profile = definition.profile
    if profile is None or definition.adapter_type is None:
        raise ValueError("This read-only verifier requires a SCPI model definition")
    allowed = {profile.identity_query, *extra_queries}
    allowed.update(
        spec.query.format(ch=ch)
        for spec in profile.commands.values()
        if spec.query
        for ch in profile.channels
    )
    # Error queries consume queue entries and are deliberately excluded here.
    allowed.discard(profile.error_query)
    for query in allowed:
        if "?" not in query.split(" ", 1)[0] or any(c in query for c in ";\r\n"):
            raise ValueError(f"Not an explicit read-only query: {query}")
    transcript = folder / "communication.jsonl"
    transcript.touch(exist_ok=False)
    report: dict[str, Any] = {
        "started_at": utc_now(),
        "adapter_id": config.adapter,
        "resource": config.resource,
        "transport": config.transport,
        "expected_serial": config.expected_serial,
        "setting_writes": 0,
        "stages": {
            key: "not_tested"
            for key in (
                "scan",
                "identity",
                "connection",
                "parameter_read",
                "reconnection",
                "parameter_write",
                "restoration",
                "physical_output",
            )
        },
        "environment": {"python": platform.python_version(), "pyvisa": pyvisa.__version__},
        "source_sha256": {
            str(path.relative_to(definition.root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(definition.root.rglob("*.py"))
            if "tests" not in path.parts
        },
        "reconnections": [],
        "scope": "Read-only verification; output state and error queue are not changed",
    }
    if capture_request:
        report["stages"]["acquisition"] = "not_tested"
        report["input_condition"] = input_condition
    if expected_model:
        report["expected_model"] = expected_model

    def check_identity(identity: DeviceIdentity | None) -> None:
        if identity is None:
            return
        if config.expected_serial and identity.serial != config.expected_serial:
            raise DeviceError("Configured serial does not match", "identity_conflict")
        if expected_model and not profile.matches_identity(identity, expected_model):
            raise DeviceError("Configured model does not match", "identity_conflict")

    app: ApplicationRuntime | None = None
    stage = "scan"
    try:
        if (
            config.adapter != definition.adapter_id
            or config.transport == "mock"
            or not config.expected_serial.strip()
        ):
            raise DeviceError("Require the exact adapter and a real asset serial", "identity_conflict")
        if root is not None and root.resolve() != application_home().resolve():
            raise DeviceError("Hardware acceptance requires the normal runtime home", "invalid_parameter")
        app = ApplicationRuntime((config,))  # Fixed per-user hardware ProcessLease.
        runtime = app

        def factory(selected: ConnectionConfig):
            if selected.adapter != config.adapter or selected.resource != config.resource:
                raise DeviceError("Only the explicit asset is allowed", "identity_conflict")
            adapter = create_adapter(selected, runtime.visa)
            if definition.adapter_type is None or not isinstance(adapter, definition.adapter_type):
                adapter.close()
                raise DeviceError("Model factory mismatch", "identity_conflict")
            adapter.transport = audit_transport(adapter.transport, allowed, transcript)
            return adapter

        def probe(candidate):
            adapter = factory(candidate.config)
            try:
                identity = adapter.identify()
                check_identity(identity)
                return identity, config.adapter
            finally:
                adapter.close()

        app.sessions.factory = factory
        app.discovery.providers = (ConfiguredDiscoveryProvider((config,)),)
        app.discovery.probe = probe
        report["scan"] = app.discovery.scan().result(timeout=90)
        failures = [item for item in report["scan"]["items"] if item.get("error")]
        if failures:
            raise DeviceError(str(failures), "connection_failed")
        report["stages"]["scan"] = "passed"
        stage = "connection"
        device_id = app.add(config)
        identity = app.connect(
            device_id, configure_acquisition=False, allow_auto_record=False, admission=check_identity
        ).result(timeout=90)
        report["identity"] = jsonable(identity)
        report["stages"].update(identity="passed", connection="passed")
        if config.transport == "visa":
            report["environment"]["visa"] = str(app.visa.manager.visalib)

        def snapshot() -> dict[str, Any]:
            session = runtime.sessions.sessions[device_id]

            def read():
                adapter = session.adapter
                assert isinstance(adapter, ScpiAdapter)
                values = dict(adapter.read_status().values)
                for operation in ("waveform", "load", "phase"):
                    if operation in profile.commands and profile.commands[operation].capability.readable:
                        for ch in profile.channels:
                            values[f"{ch}.{operation}"] = adapter.read(operation, ch)
                return jsonable(values)

            return session.worker.submit(read).result(timeout=90)

        stage = "parameter_read"
        report["initial_snapshot"] = snapshot()
        report["capabilities"] = jsonable(app.sessions.capability_snapshot(device_id))
        report["stages"][stage] = "passed"
        stage = "reconnection"
        for attempt in range(3):
            app.sessions.disconnect(device_id)
            reconnect_identity = app.connect(
                device_id, configure_acquisition=False, allow_auto_record=False, admission=check_identity
            ).result(timeout=90)
            actual = snapshot()
            report["reconnections"].append(
                {
                    "attempt": attempt + 1,
                    "identity": jsonable(reconnect_identity),
                    "snapshot": actual,
                    "identity_matches": reconnect_identity == identity,
                    "parameters_match": actual == report["initial_snapshot"],
                }
            )
            report["final_snapshot"] = actual
            if reconnect_identity != identity or actual != report["initial_snapshot"]:
                raise DeviceError(
                    "Identity or state changed during read-only verification", "readback_mismatch"
                )
        report["stages"][stage] = "passed"
        report["output_state_unchanged"] = True
        if capture_request:
            stage = "acquisition"
            session = runtime.sessions.sessions[device_id]

            def capture() -> MeasurementBatch:
                adapter = session.adapter
                assert isinstance(adapter, ScpiAdapter) and capture_request is not None
                request = capture_request(adapter)
                if request.initiate or request.allow_setup:
                    raise DeviceError("Acceptance requires a passive request", "invalid_parameter")
                return adapter.acquire(request)

            batch = session.worker.submit(capture).result(timeout=max(90, duration))
            report["traces"] = record_trace(batch, folder)
            report["stages"][stage] = "passed"
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = str(exc) or type(exc).__name__
        report["error_code"] = getattr(exc, "code", type(exc).__name__)
        blocked = report["error_code"] in {
            "KeyboardInterrupt",
            "resource_busy",
            "timeout",
            "disconnected",
            "unsupported",
            "waveform_unavailable",
            "process_busy",
            "remote_interface_mismatch",
            "acquisition_setup_blocked",
            "driver_missing",
            "connection_failed",
        }
        report["stages"][stage] = "blocked" if blocked else "failed"
        report["final_state"] = "No settings were sent; final state is unknown unless a snapshot is present"
    finally:
        if app:
            try:
                app.close()
                report["session_released"] = True
            except Exception as exc:
                report["close_error"] = str(exc)
        report["checks_passed"] = not (report.get("error") or report.get("close_error"))
        report["finished_at"] = utc_now()
        (folder / "results.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for name in ("initial_snapshot", "final_snapshot"):
            if name in report:
                (folder / f"{name}.json").write_text(
                    json.dumps(report[name], ensure_ascii=False, indent=2), encoding="utf-8"
                )
        rows = "\n".join(f"| {name} | {value} |" for name, value in report["stages"].items())
        (folder / "record.md").write_text(
            f"# {expected_model or profile.models[0]} / {config.expected_serial} — 只读核验\n\n"
            f"时间：{report['started_at']} 至 {report['finished_at']}；资源：`{config.resource}`。\n\n"
            f"| 项目 | 结果 |\n| --- | --- |\n{rows}\n\n"
            f"错误：{report.get('error', '无')}。会话释放：{report.get('session_released', False)}。\n\n"
            "只访问明确配置的目标，经型号工厂和项目会话执行；遵守全局硬件锁。只发送显式允许的查询，"
            "未修改输出或参数，未清空/消费错误队列；恢复项不适用。输出状态以初始/最终快照为准，失联时不推断最终状态。"
            "参数写入及物理输出未在本批次验收；未排查网络。\n\n"
            "[结构化结果](results.json) · [原始通信](communication.jsonl)\n",
            encoding="utf-8",
        )
    return report


def asset_folder_name(model: str, serial: str, explicit: str | None = None) -> str:
    """Keep raw identity separate from a filesystem-safe asset directory name."""
    name = explicit or f"{model}-{re.sub(r'[^A-Za-z0-9_.-]', '_', serial)}"
    if name in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise ValueError("Asset name must be a single safe directory name")
    return name


def verify_asset(
    definition: DeviceDefinition,
    config: ConnectionConfig,
    folder: Path,
    extra_queries: tuple[str, ...] = (),
    *,
    record_summary: Callable[[Path], None] | None = None,
    capture_request: Callable[[ScpiAdapter], AcquisitionRequest] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    from lab_control.storage.hardware_documents import refresh_after_batch

    folder.mkdir(parents=True, exist_ok=True)
    result = verify(definition, config, folder, extra_queries, capture_request=capture_request, **kwargs)
    if record_summary:
        record_summary(folder)
    refresh_after_batch(folder)
    return result


def main(
    definition: DeviceDefinition,
    extra_queries: tuple[str, ...] = (),
    record_summary: Callable[[Path], None] | None = None,
    *,
    capture_request: Callable[[ScpiAdapter], AcquisitionRequest] | None = None,
    audit_transport: type[QueryOnlyTransport] = QueryOnlyTransport,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--asset-name", help="Existing asset directory name, without path separators")
    args = parser.parse_args()
    configs = load_config(args.config)
    if (
        len(configs) != 1
        or configs[0].adapter != definition.adapter_id
        or not configs[0].expected_serial.strip()
        or configs[0].transport == "mock"
    ):
        parser.error("Require one exact real model configuration with an expected serial")
    config = configs[0]
    if definition.profile is None:
        parser.error("This read-only verifier requires a SCPI model definition")
    try:
        asset_name = asset_folder_name(definition.profile.models[0], config.expected_serial, args.asset_name)
    except ValueError as exc:
        parser.error(str(exc))
    folder = (
        application_home()
        / "hardware-tests"
        / asset_name
        / (datetime.now().strftime("%Y-%m-%d-%H%M%S-%f") + "-module-readonly")
    )
    folder.mkdir(parents=True, exist_ok=False)
    result = verify_asset(
        definition,
        config,
        folder,
        extra_queries,
        record_summary=record_summary,
        capture_request=capture_request,
        audit_transport=audit_transport,
    )
    print(folder, flush=True)
    print(json.dumps(result["stages"], ensure_ascii=False), flush=True)
    return int(bool(result.get("error") or result.get("close_error")))
