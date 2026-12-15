"""Reusing an HTTP connection must never authorize the next tenant of an IP."""

import json
from unittest.mock import MagicMock, patch

import pytest

from lab_control.domain.instruments import DeviceError
from lab_control.instruments.devices.liquid_moku_pro.protocol import Rest


def server(serial="123", *, model="Moku:Pro", os="4.4.2", close_after_serial=False):
    conn = MagicMock()
    conn.timeout = 3
    conn.sock = object()

    def response():
        path = conn.request.call_args.args[1]
        values = {
            "/api/moku/describe": {"hardware": model, "mokuOS": os},
            "/api/moku/serial_number": serial,
        }
        reply = MagicMock(status=200)
        reply.read.return_value = json.dumps({"success": True, "data": values.get(path, {})}).encode()
        if close_after_serial and path == "/api/moku/serial_number":
            conn.sock = None
        return reply

    conn.getresponse.side_effect = response
    return conn


@pytest.mark.parametrize("reason", ["http_close", "expired", "explicit_close"])
@pytest.mark.parametrize(
    ("changed", "code"),
    [
        ({"serial": "124"}, "identity_conflict"),
        ({"model": "Other"}, "identity_conflict"),
        ({"os": "4.4.8"}, "qualification_stale"),
        ({"close_after_serial": True}, "disconnected"),
    ],
)
def test_reopen_rechecks_before_control_or_release(reason, changed, code):
    first, other = server(), server(**changed)
    with patch("http.client.HTTPConnection", side_effect=[first, other]):
        api = Rest("moku://192.0.2.12", 3, keep_alive=True)
        api.identity("000123")
        api.key = "test-owned"
        if reason == "http_close":
            first.sock = None
        elif reason == "expired":
            api.last_response -= 50
        else:
            api.close()
        with pytest.raises(DeviceError) as exc:
            api.call("POST", "moku/relinquish_ownership")
        assert exc.value.code == code
        assert api.connection is None and other.request.called
        assert all(
            call.args[0] == "GET" and "Moku-Client-Key" not in call.args[3]
            for call in other.request.call_args_list
        )


def test_verified_reopen_sends_one_requested_command_and_no_key_on_identity_queries():
    first, new = server(), server()
    with patch("http.client.HTTPConnection", side_effect=[first, new]):
        api = Rest("moku://192.0.2.12", 3, keep_alive=True)
        api.identity("123")
        api.key = "test-owned"
        api.call("GET", "mim/get_instruments")
        assert first.request.call_count == 3
        api.close()
        api.call("POST", "moku/relinquish_ownership")
        assert [c.args[:2] for c in new.request.call_args_list] == [
            ("GET", "/api/moku/describe"),
            ("GET", "/api/moku/serial_number"),
            ("POST", "/api/moku/relinquish_ownership"),
        ]
        assert [c.args[3].get("Moku-Client-Key") for c in new.request.call_args_list] == [
            None,
            None,
            "test-owned",
        ]


def test_unverified_target_cannot_be_claimed():
    api = Rest("moku://192.0.2.12", 3)
    with patch("http.client.HTTPConnection") as create, pytest.raises(DeviceError) as exc:
        api.call("POST", "moku/claim_ownership")
    assert exc.value.code == "identity_required" and not create.called
