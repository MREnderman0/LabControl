"""Route physical front-panel ports to the requested Moku instrument."""

import re

import numpy as np

from lab_control.domain.instruments import (
    ApplyResult,
    Capability,
    CapabilitySet,
    DeviceError,
    DeviceStatus,
    Measurement,
    MeasurementBatch,
    Parameter,
    ParameterReading,
    Quality,
    Unsupported,
    ValidationError,
)

from . import provision
from .capture_settings import (
    ACK_ONLY,
    CAPTURE,
    apply_capture,
    capture_capabilities,
    wire_parameters,
)
from .protocol import ADAPTER, CHANNELS, FOUR_SLOT_SESSION, Rest

ROLES = {
    "signal_generator": "waveformgenerator",
    "oscilloscope": "oscilloscope",
    "spectrum_analyzer": "spectrumanalyzer",
}
KINDS = {"waveform": "oscilloscope", "spectrum": "spectrum_analyzer"}
LABELS = {
    "signal_generator": "信号源",
    "oscilloscope": "示波器",
    "spectrum_analyzer": "频谱仪",
}
FRONTEND = {
    "impedance": ("50Ohm", "1MOhm"),
    "coupling": ("DC", "AC"),
    "attenuation": ("0dB", "20dB", "40dB"),
    "bandwidth": ("300MHz", "600MHz"),
}


def schema(config):
    return CapabilitySet(
        "oscilloscope",
        CHANNELS,
        (
            Capability(
                "connect_generator_channel",
                writable=True,
                requires_confirmation=True,
                channel_scoped=True,
            ),
            Capability(
                "shared_frontend",
                {
                    key: Parameter(
                        "enum",
                        choices=tuple(v.upper() for v in options),
                        required=False,
                    )
                    for key, options in FRONTEND.items()
                },
                writable=True,
                readable=True,
                requires_confirmation=True,
                channel_scoped=True,
                partial_update="native",
            ),
            Capability("attach_workspace", writable=True, requires_confirmation=True),
            *capture_capabilities(),
            Capability(
                "standard_waveform",
                {
                    "frequency": Parameter(unit="Hz", minimum=1, maximum=1e6),
                    "amplitude": Parameter(unit="Vpp", minimum=0.004, maximum=0.1),
                },
                writable=True,
                requires_confirmation=True,
                channel_scoped=True,
            ),
            Capability(
                "waveform_stop",
                writable=True,
                requires_confirmation=True,
                channel_scoped=True,
            ),
            Capability(
                "select_measurement_input",
                {"role": Parameter("enum", choices=("WAVEFORM", "SPECTRUM"))},
                writable=True,
                requires_confirmation=True,
                channel_scoped=True,
            ),
        ),
    )


def slot_map(names):
    if not isinstance(names, list) or len(names) != 4 or not all(isinstance(n, str) for n in names):
        raise Unsupported("设备未返回有效的四槽功能清单，请检查多仪器模式")
    normalized = [n.replace(" ", "").lower() for n in names]
    return {role: normalized.index(group) + 1 for role, group in ROLES.items() if group in normalized}


def routes(rows):
    if not isinstance(rows, list):
        raise DeviceError("路由回包格式无效")
    result = {}
    for row in rows:
        dest, src = row["destination"], row["source"]
        if dest in result or not all(isinstance(x, str) for x in (dest, src)):
            raise DeviceError("路由不明确，停止操作")
        result[dest] = src
    return result


class Adapter:
    adapter_id = ADAPTER

    def __init__(self, config, api=None):
        self.config = config
        self.api = api or Rest(config.resource, config.timeout, keep_alive=True)
        try:
            self.identity = self.api.identity(config.expected_serial)
        except Exception:
            self.api.close()
            raise
        self.slots: dict[str, int] = {}
        self.output_receipts: dict[str, dict] = {}
        self.empty_slots: set[int] = set()
        self.last_started_output = None

    def identify(self):
        return self.identity

    def capabilities(self):
        return schema(self.config)

    def read_settings(self, operations, channel=1):
        readable = {op for op, (method, _) in CAPTURE.items() if method not in ACK_ONLY}
        requested = [
            op for op in operations if op in readable or op in {"shared_frontend", "scope_samplerate"}
        ]
        if not requested:
            return ()
        if channel not in CHANNELS:
            raise ValidationError("无效的物理输入通道")
        if not self.api.key:
            return tuple(
                ParameterReading(op, channel, quality=Quality.STALE, error="等待启用测量功能")
                for op in requested
            )
        self._attach()
        readings = []
        for op in requested:
            if op == "shared_frontend":
                data = self._frontend(channel)
            else:
                role = "oscilloscope" if op.startswith("scope_") else "spectrum_analyzer"
                if role not in self.slots:
                    readings.append(
                        ParameterReading(
                            op,
                            channel,
                            quality=Quality.STALE,
                            error=f"{LABELS[role]}尚未启用",
                        )
                    )
                    continue
                method = "samplerate" if op == "scope_samplerate" else CAPTURE[op][0]
                data = self._slot(role, "GET", "get_" + method)
                if not isinstance(data, dict) or not data:
                    raise DeviceError("采集参数读回无效")
            readings.append(ParameterReading(op, channel, data, "instrument"))
        return tuple(readings)

    @property
    def capability_details(self):
        return {
            "workspace_attached": bool(self.api.key),
            "output_receipts": self.output_receipts.copy(),
            "available_roles": list(self.slots),
        }

    def read_status(self):
        # No ownership claim. While recording locks writes, another role may join
        # only an already verified input; checking this must not disturb the recorder.
        values = {
            "model": self.identity.model,
            "attached": self.capability_details["workspace_attached"],
        }
        if values["attached"]:
            self._attach()
            mapping = self._routes()
            values["measurement_inputs"] = {
                kind: list(self._inputs(role, mapping)) for kind, role in KINDS.items() if role in self.slots
            }
        return DeviceStatus(values)

    def _attach(self, role=None, *, confirmed=False, deploy=True):
        # Only a confirmed user action may claim; discovery and sampling never deploy or claim.
        newly_claimed = not self.api.key
        if newly_claimed:
            if not confirmed:
                raise DeviceError(
                    "请先在测量面板开始监测，或在信号源面板开启输出",
                    "acquisition_setup_blocked",
                )
            self.api.call(
                "POST",
                "moku/claim_ownership",
                dict(
                    force_connect=False,
                    force_deploy=False,
                    ignore_busy=False,
                    persist_state=True,
                    client_name="LabControl",
                ),
            )
        try:
            if newly_claimed and FOUR_SLOT_SESSION in self.config.options:
                # MokuOS 4.4 starts each client outside MiM, even with persisted state.
                # Only explicitly commissioned assets may select this platform.
                self._open_platform()
            try:
                names = self.api.call("GET", "mim/get_instruments")
            except DeviceError as exc:
                if not (
                    newly_claimed
                    and confirmed
                    and role
                    and FOUR_SLOT_SESSION not in self.config.options
                    and "multi-instrument mode is not enabled" in str(exc).lower()
                ):
                    raise
                self._open_platform()
                names = self.api.call("GET", "mim/get_instruments")
            self.slots = slot_map(names)
            if role and role not in self.slots:
                if not confirmed or not deploy:
                    raise DeviceError(f"{LABELS[role]}尚未启用", "acquisition_setup_blocked")
                if "" not in names:
                    raise Unsupported(f"设备资源已占满，无法加载{LABELS[role]}；请先释放闲置功能")
                slot = names.index("") + 1
                provision.deploy(self.api, role, ROLES[role], slot)
                names = self.api.call("GET", "mim/get_instruments")
                self.slots = slot_map(names)
                if self.slots.get(role) != slot:
                    raise DeviceError(f"设备未确认加载{LABELS[role]}")
            self.empty_slots = {i for i, name in enumerate(names, 1) if not name}
        except Exception as exc:
            self.slots = {}
            if newly_claimed:
                try:
                    self._release_ownership()
                except Exception as cleanup:
                    exc.add_note(f"Could not confirm ownership release: {cleanup}")
                finally:
                    self.close_local()
            raise

    def _open_platform(self):
        try:
            self.api.call("GET", "moku/platform/4")
        except DeviceError as exc:
            if "bitstream is unavailable" not in str(exc).lower() and "no_bit_stream" not in str(exc).lower():
                raise
            # Device reported a missing image, including the empty placeholders used at boot.
            provision.prepare_platform(self.api)
            self.api.call("GET", "moku/platform/4")

    def _slot(self, role, method, operation, params=None):
        if role not in self.slots:
            raise DeviceError(f"{LABELS[role]}尚未启用", "acquisition_setup_blocked")
        return self.api.call(method, f"slot{self.slots[role]}/{ROLES[role]}/{operation}", params)

    def _routes(self):
        return routes(self.api.call("GET", "mim/get_connections"))

    def _frontend(self, ch):
        read = self.api.call("POST", "mim/get_frontend", {"channel": ch})
        if not isinstance(read, dict) or not read:
            raise DeviceError("模拟前端读回无效")
        if "attenuation" not in read and read.get("gain") in ("0dB", "-20dB", "-40dB"):
            read = {**read, "attenuation": read["gain"].lstrip("-")}
        return read

    def _inputs(self, role, mapping):
        slot = self.slots[role]
        sources = self._slot(role, "GET", "get_sources") if role == "oscilloscope" else None
        if role == "oscilloscope" and not isinstance(sources, list):
            raise DeviceError("示波器通道来源回包无效，停止接线和采样", "parse_error")
        inputs: dict[int, int] = {}
        for index, letter in enumerate("ABCD", 1):
            src = mapping.get(f"Slot{slot}In{letter}", "")
            if not re.fullmatch(r"Input[1-4]", src):
                continue
            ch = int(src[-1])
            if sources is None:
                inputs.setdefault(ch, index)
            else:
                for row in sources:
                    if (
                        row["enabled"] is True
                        and row["source"] in (f"Input{index}", f"GenericInput{letter}")
                        and row["channel"] in CHANNELS
                    ):
                        inputs.setdefault(ch, row["channel"])
        return inputs

    def _input(self, role, ch, mapping):
        inputs = self._inputs(role, mapping)
        if ch in inputs:
            return inputs[ch]
        raise DeviceError(f"{LABELS[role]} IN{ch} 没有对应输入路由", "acquisition_setup_blocked")

    def _snapshot(self, role, ch):
        logical = self._input(role, ch, self._routes())
        frontend = self._frontend(ch)
        getters = (
            (
                "get_timebase",
                "get_samplerate",
                "get_acquisition_mode",
                "get_interpolation",
            )
            if role == "oscilloscope"
            else ("get_span", "get_rbw", "get_window")
        )
        settings = {k.removeprefix("get_"): self._slot(role, "GET", k) for k in getters}
        if not all(isinstance(v, dict) and v for v in settings.values()):
            raise DeviceError("仪器配置回包不完整")
        if not all(isinstance(obj, dict) and obj for obj in (frontend, settings)):
            raise DeviceError("采集参数回读不完整")
        return logical, frontend, settings

    def acquire(self, request):
        request.validate()
        if (
            request.kind not in KINDS
            or len(request.channels) != 1
            or request.channels[0] not in CHANNELS
            or request.initiate
            or request.waveform_extent == "memory"
        ):
            raise Unsupported("每面板一次选择一个物理通道，仅读取已部署仪器的完整帧")
        role, ch = KINDS[request.kind], request.channels[0]
        self._attach(role)
        before = self._snapshot(role, ch)
        params = dict(
            wait_reacquire=True,
            wait_complete=True,
            timeout=max(0.1, self.config.timeout * 0.7),
        )
        spectrum = request.kind == "spectrum"
        if spectrum:
            params.update(units="dBm", psdUnits=False, strict=True)
        frame = self._slot(role, "POST", "get_data", params)
        # Malformed data is a parse failure, not a transient settings change.
        try:
            x, y = (np.asarray(frame[k]) for k in ("frequency" if spectrum else "time", f"ch{before[0]}"))
            if (
                not all(
                    a.dtype.kind in "ifu"
                    and a.ndim == 1
                    and 2 <= a.size <= 4_000_000
                    and np.isfinite(a).all()
                    for a in (x, y)
                )
                or x.shape != y.shape
                or not (x[1:] > x[:-1]).all()
            ):
                raise ValueError("axis or trace invalid")
        except (KeyError, TypeError, ValueError) as exc:
            raise DeviceError("无效帧，未显示或保存", "parse_error") from exc
        if self._snapshot(role, ch) != before:
            raise DeviceError("采集中路由或输入参数改变", "configuration_changed")
        label = f"{LABELS[role]} IN{ch}"
        measurement = Measurement(
            "spectrum" if spectrum else "voltage",
            "dBm" if spectrum else "V",
            y,
            ch,
            x,
            "Hz" if spectrum else "s",
            metadata={"channel_label": label},
        )
        return MeasurementBatch(
            self.identity,
            (measurement,),
            {"channel": label, "frontend": before[1], "settings": before[2]},
            validation="full",
        )

    def apply(self, command):
        ch, op = command.channel, command.operation
        if type(ch) is not int or ch not in CHANNELS or not command.confirmed:
            raise ValidationError("选择有效通道并明确确认操作")
        cap = self.capabilities().get(op)
        if not cap.writable:
            raise Unsupported("此参数只支持读回")
        params = cap.validate(command.parameters)
        if op == "shared_frontend" and not params:
            raise ValidationError("请选择要修改的模拟前端参数")
        if op in CAPTURE:
            body = wire_parameters(op, params)
            self._attach(
                "oscilloscope" if op.startswith("scope_") else "spectrum_analyzer",
                confirmed=True,
            )
            return apply_capture(self, op, params, body, ch)
        role = None
        if op == "select_measurement_input":
            role = KINDS[params["role"].lower()]
        elif op not in {"attach_workspace", "shared_frontend"}:
            role = "signal_generator"
        self._attach(role, confirmed=True, deploy=op != "waveform_stop")
        if op == "attach_workspace":
            return ApplyResult(
                "success",
                op,
                params,
                {"slots": self.slots, "connections": self._routes()},
                acknowledged=True,
            )
        mapping = self._routes()
        if op == "shared_frontend":
            consumers = [dest for dest, src in mapping.items() if src == f"Input{ch}"]
            allowed = {
                f"Slot{self.slots[r]}In{letter}"
                for r in KINDS.values()
                if r in self.slots
                for letter in "ABCD"
            }
            if not consumers or not set(consumers) <= allowed:
                raise Unsupported("物理通道未连接到测量槽或同时驱动其他目的端，禁止修改前端")
            baseline = self._frontend(ch)
            target = {}
            for key, options in FRONTEND.items():
                value = {v.upper(): v for v in options}.get(params.get(key), baseline.get(key))
                if value not in options:
                    raise Unsupported(f"无法保留当前模拟前端设置 {key}")
                target[key] = value
            self.api.call("POST", "mim/set_frontend", {"channel": ch, "strict": True, **target})
            read = self._frontend(ch)
            if any(read.get(k) != v for k, v in target.items()):
                raise DeviceError("前端读回与设置不符，最终状态待核实")
            return ApplyResult("success", op, params, read, 1)
        if op == "select_measurement_input":
            role = KINDS[params["role"].lower()]
            # Preserve an existing mapping, including cross-wired scope display sources.
            try:
                self._input(role, ch, mapping)
            except DeviceError as exc:
                if exc.code != "acquisition_setup_blocked":
                    raise
                slot = self.slots[role]
                # MiM builds a default chain to adjacent instrument inputs. Updating this
                # panel's input leaves those links intact. Preserve unrelated experiments.
                panel_inputs = {f"Slot{i}In{letter}" for i in self.slots.values() for letter in "ABCD"}
                if any(
                    src.startswith(f"Slot{slot}Out")
                    and dst not in panel_inputs
                    and not self._is_empty_port(dst, "In")
                    for dst, src in mapping.items()
                ):
                    raise Unsupported("此测量功能驱动其他设备或物理输出，无法独立切换输入")
                if role == "oscilloscope" and not any(
                    row["enabled"] is True and row["source"] in ("Input1", "GenericInputA")
                    for row in self._slot(role, "GET", "get_sources")
                ):
                    raise Unsupported("请在原配置中启用第一路槽输入作为示波器数据源")
                delta = {"destination": f"Slot{slot}InA", "source": f"Input{ch}"}
                previous = mapping.get(delta["destination"])
                if previous and not re.fullmatch(r"Input[1-4]", previous):
                    panel_sources = {f"Slot{i}Out{letter}" for i in self.slots.values() for letter in "ABCD"}
                    if previous not in panel_sources and not self._is_empty_port(previous, "Out"):
                        raise Unsupported(f"所选测量输入由 {previous} 驱动，不覆盖已有路由")
                self.api.call("POST", "mim/set_connections", {"connections": [delta]})
                after = self._routes()
                if after != {**mapping, delta["destination"]: delta["source"]}:
                    raise DeviceError("路由读回不符，最终状态待核实")
                self._input(role, ch, after)
            return ApplyResult("success", op, params, {"channel": f"{LABELS[role]} IN{ch}"}, 1)
        role = "signal_generator"
        slot = self.slots[role]
        dest = f"Output{ch}"
        if op != "waveform_stop" and self.last_started_output and self.last_started_output != dest:
            previous_source = mapping.get(self.last_started_output)
            if previous_source not in self._disabled_sources(slot):
                raise Unsupported(
                    f"请先关闭 {self.last_started_output.replace('Output', 'OUT')} 并确认已停止输出"
                )
        src = mapping.get(dest)
        changes = {}
        if op != "waveform_stop" and (
            src is None or self._is_empty_port(src, "Out") or list(mapping.values()).count(src) > 1
        ):
            src, changes = self._plan_output(slot, dest, mapping)
        match = re.fullmatch(rf"Slot{slot}Out([A-D])", src or "")
        if not match or (op == "waveform_stop" and list(mapping.values()).count(src) != 1):
            raise Unsupported(f"信号源 OUT{ch} 无独占路由，不覆盖其他功能")
        logical = "ABCD".index(match[1]) + 1
        body = {"channel": logical, "strict": True, "type": "Off"}
        if op == "standard_waveform":
            if (
                self.api.call("POST", "mim/get_output", {"channel": ch}).get("output_gain") != "0dB"
                or self._slot(role, "POST", "get_output_termination", {"channel": logical}).get("termination")
                != "50Ohm"
            ):
                raise ValidationError("只允许已核实 0 dB 增益及 50 Ω 终端设置的输出")
            body.update(type="Sine", offset=0, **params)
        if changes:
            for target in changes:
                self.output_receipts.pop(target.removeprefix("Output"), None)
            self.api.call(
                "POST",
                "mim/set_connections",
                {
                    "connections": [
                        {"destination": target, "source": source} for target, source in changes.items()
                    ]
                },
            )
            mapping = {**mapping, **changes}
            if self._routes() != mapping or list(mapping.values()).count(src) != 1:
                raise DeviceError("输出路由读回不符，停止开启信号")
        if op == "connect_generator_channel":
            return ApplyResult(
                "success",
                op,
                params,
                {
                    "channel": f"信号源 OUT{ch}",
                    "source": src,
                    "connections": mapping,
                    "generator_summary": self._slot(role, "GET", "summary"),
                },
                1,
            )
        # A write or its verification can fail after the instrument changed the output.
        self.output_receipts[str(ch)] = {"state": "uncertain"}
        if op == "standard_waveform":
            self.last_started_output = dest
        ack = self._slot(role, "POST", "generate_waveform", body)
        if (
            not isinstance(ack, dict)
            or ack.get("type") != body["type"]
            or any(ack.get(k) != body[k] for k in ("frequency", "amplitude", "offset") if k in body)
            or self._routes() != mapping
        ):
            raise DeviceError("输出回执或路由异常，最终状态待核实；不会重发")
        self.output_receipts[str(ch)] = (
            {"state": "on", "frequency": ack["frequency"], "amplitude": ack["amplitude"]}
            if body["type"] == "Sine"
            else {"state": "off"}
        )
        return ApplyResult("success", op, params, {"channel": f"信号源 OUT{ch}"}, 1, acknowledged=True)

    def _is_empty_port(self, endpoint, direction):
        match = re.fullmatch(rf"Slot([1-4]){direction}[A-D]", endpoint or "")
        return bool(match and int(match[1]) in self.empty_slots)

    def _disabled_sources(self, slot):
        summary = self._slot("signal_generator", "GET", "summary")
        rows = re.findall(r"^Output ([1-4A-D]) \(([^)]+)\)", summary, re.MULTILINE | re.IGNORECASE)
        return [
            f"Slot{slot}Out{letter.upper() if letter.isalpha() else 'ABCD'[int(letter) - 1]}"
            for letter, state in rows
            if state.lower() == "off" and sum(other.upper() == letter.upper() for other, _ in rows) == 1
        ]

    def _plan_output(self, slot, dest, mapping):
        ports = self._disabled_sources(slot)
        previous = mapping.get(dest)
        if previous and previous not in ports and not self._is_empty_port(previous, "Out"):
            raise Unsupported("所选输出已有其他用途，不能自动改接")
        for source in ports:
            used = [d for d, s in mapping.items() if s == source and d != dest]
            if not used:
                return source, {dest: source}
        # Rebuild from device readback, including after an application restart. Only move
        # disabled generator-to-DAC routes; never move a source used by another instrument.
        # The vendor routing API replaces destinations and has no disconnect operation.
        for source in ports:
            old = [d for d, s in mapping.items() if s == source and d != dest]
            if not all(re.fullmatch(r"Output[1-4]", d) for d in old):
                continue
            for muted in ports:
                if muted != source and all(
                    re.fullmatch(r"Output[1-4]", d) for d, s in mapping.items() if s == muted
                ):
                    changes = dict.fromkeys(old, muted)
                    changes[dest] = source
                    return source, changes
        raise Unsupported("没有可安全改接的空闲信号源，请先关闭正在使用的输出")

    def _release_ownership(self):
        if self.api.key:
            self.api.call("POST", "moku/relinquish_ownership")
            self.api.key = None

    def close(self):
        try:
            self._release_ownership()
        finally:
            self.close_local()

    def close_local(self):
        try:
            self.api.close()
        finally:
            self.api.key = None
            self.slots = {}
            self.output_receipts.clear()
