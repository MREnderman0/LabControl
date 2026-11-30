import pytest

from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import AcquisitionRequest, DeviceCommand, DeviceError
from lab_control.instruments.devices.liquid_moku_pro import provision
from lab_control.instruments.devices.liquid_moku_pro.adapter import ROLES, Adapter
from lab_control.instruments.devices.liquid_moku_pro.protocol import ADAPTER

from .test_protocol import Wire


def device(wire):
    return Adapter(ConnectionConfig("moku://lab.invalid", ADAPTER, "moku", expected_serial="88"), wire)


@pytest.mark.parametrize(
    "names,slot",
    [(["", "", "", ""], 1), (["Other", "", "", ""], 2), (["Other", "", "", "Spectrum Analyzer"], 4)],
)
def test_spectrum_only_from_any_position(monkeypatch, names, slot):
    wire = Wire()
    wire.names, wire.routes = names.copy(), {}
    loaded = []

    def deploy(api, role, group, target):
        assert group == ROLES["spectrum_analyzer"] and not api.names[target - 1]
        api.names[target - 1] = "Spectrum Analyzer"
        loaded.append(target)

    monkeypatch.setattr(provision, "deploy", deploy)
    original = wire.call

    def call(method, path, params=None):
        if path == f"slot{slot}/spectrumanalyzer/get_data":
            return {"frequency": [94500, 97000, 99500], "ch1": [-88, -87, -88]}
        return original(method, path, params)

    wire.call = call
    dev = device(wire)
    dev.apply(DeviceCommand("spectrum_span", {"frequency1": 94500, "frequency2": 99500}, 4, True))
    dev.apply(DeviceCommand("select_measurement_input", {"role": "SPECTRUM"}, 4, True))
    m = dev.acquire(AcquisitionRequest("spectrum", (4,))).measurements[0]
    assert m.channel == 4 and m.metadata["channel_label"] == "频谱仪 IN4"
    assert wire.routes == {f"Slot{slot}InA": "Input4"}
    assert loaded == ([] if slot == 4 else [slot])
    assert dev.read_status().values["measurement_inputs"] == {"spectrum": [4]}


def test_full_device_preserves_functions_and_routes():
    wire = Wire()
    wire.names = ["Other", "Waveform Generator", "Other", "Other"]
    before = wire.routes.copy()
    with pytest.raises(DeviceError, match="占满"):
        device(wire).apply(DeviceCommand("select_measurement_input", {"role": "SPECTRUM"}, 4, True))
    assert wire.routes == before and wire.key is None


def test_any_physical_output_without_fanout():
    wire = Wire()
    wire.routes = {}
    original = wire.call
    wire.call = lambda m, p, v=None: (
        "Output A (off)\nOutput B (off)" if p.endswith("/summary") else original(m, p, v)
    )
    dev = device(wire)
    for ch in (1, 2, 3, 4, 1, 3):
        dev.apply(DeviceCommand("connect_generator_channel", {}, ch, True))
        src = wire.routes[f"Output{ch}"]
        assert list(wire.routes.values()).count(src) == 1
    assert not any(p.endswith("generate_waveform") for _, p, _ in wire.calls)


def test_reconnect_uses_muted_routes_and_refuses_switch_from_live_old_port():
    wire = Wire()
    original = wire.call
    modes = {"A": "off", "B": "off"}

    def call(method, path, params=None):
        if path.endswith("/summary"):
            return "\n".join(f"Output {letter} ({state})" for letter, state in modes.items())
        return original(method, path, params)

    wire.call = call
    wire.routes = {"Output1": "Slot2OutA", **{f"Output{n}": "Slot2OutB" for n in (2, 3, 4)}}
    dev = device(wire)
    dev.apply(DeviceCommand("standard_waveform", {"frequency": 1000, "amplitude": 0.02}, 1, True))
    modes["A"] = "on"
    before = wire.routes.copy()
    with pytest.raises(DeviceError, match="OUT1"):
        dev.apply(DeviceCommand("connect_generator_channel", {}, 4, True))
    assert before == wire.routes
    dev.apply(DeviceCommand("waveform_stop", {}, 1, True))
    modes["A"] = "off"
    dev.close()
    fresh = device(wire)
    result = fresh.apply(DeviceCommand("connect_generator_channel", {}, 4, True))
    assert result.readback["source"] == "Slot2OutA"
    assert list(wire.routes.values()).count("Slot2OutA") == 1


def test_official_image_requires_verified_payload_and_device_ack(tmp_path, monkeypatch):
    import hashlib
    import io
    import json
    import tarfile

    root = tmp_path / "Liquid Instruments/Moku/Binaries/instruments/21738/mokupro"
    root.mkdir(parents=True)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    name = "04-002-03"
    filename = name + ".mokuinst"
    payload = b"test spectrum image"
    digest = hashlib.sha256(payload).hexdigest()
    (root / "_manifest.json").write_text(json.dumps({"bitstreams": {filename: digest}}), encoding="utf-8")
    manifest = {"items": [{"_id": "li:sa", "version": "21738", "slot": 3, "sha256": digest}]}
    with tarfile.open(root / filename, "w") as archive:
        for label, data in [("MANIFEST", json.dumps(manifest).encode()), (name, payload)]:
            entry = tarfile.TarInfo(label)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

    class Api:
        installed = []
        uploads = 0
        acknowledge = False

        def call(self, method, path, body=None):
            if path == "moku/describe":
                return {"instruments_build": 21738}
            if path == "v2/bitstreams":
                return self.installed
            assert method == "POST" and path == "bitstreams/upload/" + filename
            assert body == (root / filename).read_bytes()
            self.uploads += 1
            if self.acknowledge:
                self.installed = [{"filename": name, "sha256": digest}]

    api = Api()
    with pytest.raises(DeviceError, match="校验失败"):
        provision.ensure_image(api, name, "li:sa", 0)
    assert api.uploads == 0
    with pytest.raises(DeviceError, match="未确认"):
        provision.ensure_image(api, name, "li:sa", 3)
    api.acknowledge = True
    provision.ensure_image(api, name, "li:sa", 3)
    provision.ensure_image(api, name, "li:sa", 3)
    assert api.uploads == 2
