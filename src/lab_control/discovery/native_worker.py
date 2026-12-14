"""Isolate SDK and VISA enumeration from the session process and its handles.

The runtime retains its hardware gate throughout the child lifetime. Only metadata
providers can run here. No adapter, identity query, inventory or application runtime
is constructed. Use an isolated UTF-8 exchange directory because the frozen Windows
GUI has no standard streams. Never import or execute the caller's top-level script.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from lab_control.discovery.providers import VendorSdkDiscoveryProvider, VisaDiscoveryProvider
from lab_control.discovery.types import DiscoveryCandidate
from lab_control.domain.connections import ConnectionConfig
from lab_control.domain.instruments import DeviceError
from lab_control.transport.visa import VisaRuntime

_ENV = "LAB_CONTROL_ENUMERATION_DIR"


def request_for(provider):
    from lab_control.discovery.lan import LanDiscoveryProvider

    if type(provider) is VendorSdkDiscoveryProvider:
        return {"kind": "sdk", "configs": [asdict(cfg) for cfg in provider.configurations]}
    if type(provider) in (VisaDiscoveryProvider, LanDiscoveryProvider):
        request = {"kind": provider.name, "library": provider.runtime.library}
        if isinstance(provider, LanDiscoveryProvider):
            request["settings"] = asdict(provider.settings)
        return request
    adapter = getattr(provider, "isolated_enumeration_adapter", "")
    if adapter:
        return {"kind": "model", "adapter": adapter}
    return None


def _config(data):
    return ConnectionConfig(**{**data, "aliases": tuple(data["aliases"]), "options": tuple(data["options"])})


def _enumerate(request):
    kind = request["kind"]
    if kind == "sdk":
        return VendorSdkDiscoveryProvider(tuple(_config(cfg) for cfg in request["configs"])).enumerate()
    if kind == "model":
        from lab_control.instruments.registry import DEVICE_DEFINITIONS

        factory = DEVICE_DEFINITIONS[request["adapter"]].discovery_factory
        if factory and getattr(factory, "isolated_enumeration_adapter", None) == request["adapter"]:
            provider = factory()
            if request.get("recovery"):
                return getattr(provider, "enumerate_for_recovery", provider.enumerate)()
            return provider.enumerate()
    if kind in {"visa", "lan"}:
        runtime = VisaRuntime(request["library"])
        try:
            if kind == "visa":
                return VisaDiscoveryProvider(runtime).enumerate()
            from lab_control.discovery.lan import LanDiscoveryProvider, LanDiscoverySettings

            return LanDiscoveryProvider(runtime, LanDiscoverySettings(**request["settings"])).enumerate()
        finally:
            runtime.close()
    raise DeviceError("未知的枚举来源", "invalid_parameter")


def main() -> int:
    location = os.environ.pop(_ENV, "")
    if not location:
        return 2
    directory = Path(location)
    if not directory.is_absolute() or not directory.name.startswith("labcontrol-enum-"):
        return 2
    envelope = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    if envelope.get("parent") != os.getppid():
        return 2
    result: dict
    try:
        result = {"items": [asdict(candidate) for candidate in _enumerate(envelope["request"])]}
    except Exception as exc:
        result = {"code": getattr(exc, "code", "driver_error"), "error": str(exc)}
    with (directory / "result.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, ensure_ascii=False)
    return 0


def worker_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--enumeration-worker"]
    # Windows virtual environments use a launcher which starts another process.
    # Start the interpreter directly so the managed PID always owns the driver.
    executable = getattr(sys, "_base_executable", sys.executable) if os.name == "nt" else sys.executable
    return [executable, "-m", "lab_control.discovery.native_worker"]


def run_isolated(request, stop, deadline):
    if stop.is_set() or time.monotonic() >= deadline:
        raise DeviceError("原生枚举已取消或超时", "enumeration_timeout")
    with tempfile.TemporaryDirectory(prefix="labcontrol-enum-") as name:
        directory = Path(name).resolve()
        (directory / "request.json").write_text(
            json.dumps({"request": request, "parent": os.getpid()}, ensure_ascii=False), encoding="utf-8"
        )
        env = {**os.environ, _ENV: str(directory)}
        if os.name == "nt" and not getattr(sys, "frozen", False) and sys.prefix != sys.base_prefix:
            env["__PYVENV_LAUNCHER__"] = sys.executable
        child = subprocess.Popen(
            worker_command(),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            while child.poll() is None:
                if stop.wait(0.05) or time.monotonic() >= deadline:
                    raise DeviceError("原生枚举已取消或超时", "enumeration_timeout")
        finally:
            if child.poll() is None:
                try:
                    child.kill()
                finally:
                    # Remain busy if Windows has not yet reaped this worker. The
                    # runtime bounds its wait separately and keeps its gate held.
                    child.wait()
        if child.returncode:
            raise DeviceError(f"原生枚举进程异常退出 ({child.returncode})", "driver_error")
        result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        if "error" in result:
            raise DeviceError(result["error"], result["code"])
        return tuple(
            DiscoveryCandidate(**{**item, "config": _config(item["config"])}) for item in result["items"]
        )


if __name__ == "__main__":
    raise SystemExit(main())
