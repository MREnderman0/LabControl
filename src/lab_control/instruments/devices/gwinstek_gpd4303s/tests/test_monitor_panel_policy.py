from lab_control.domain.instruments import AcquisitionRequest

from .test_adapter import runtime_fixture


def test_monitor_uses_one_remote_transition_and_no_electrical_controls(tmp_path, qtbot):
    app, key, wire = runtime_fixture(tmp_path)
    with app:
        assert wire.history[:2] == ["REMOTE", "*IDN?"]
        app.monitoring.start(key, (AcquisitionRequest(channels=(1,), points=1),), interval=0.05)
        qtbot.waitUntil(lambda: sum(c.startswith("IOUT1") for c in wire.history) >= 2)
        app.monitoring.stop(key).result(3)
        app.sessions.disconnect(key)
        assert [c for c in wire.history if "?" not in c] == ["REMOTE", "LOCAL"]
        assert not wire.output
