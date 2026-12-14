"""Bounded collection of read-only provider metadata, shared with desktop polling."""

import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import nullcontext
from dataclasses import dataclass, field

from lab_control.domain.instruments import DeviceError


@dataclass
class _Call:
    deadline: float
    future: Future = field(default_factory=Future)
    stop: threading.Event = field(default_factory=threading.Event)


class Enumeration:
    def __init__(self, workers: int, *, isolate_native: bool = False, sessions=None):
        self.isolate_native = isolate_native
        self.sessions = sessions
        self.capacity = max(8, workers)
        self.lock = threading.Lock()
        self.active: dict[str, _Call] = {}
        self.closing = False
        self.timeout = 12.0

    def busy(self):
        return bool(self.pending_names())

    def pending_names(self):
        with self.lock:
            return sorted(name for name, call in self.active.items() if not call.future.done())

    def _run(self, provider, call, recovery):
        try:
            request = None
            if self.isolate_native:
                from lab_control.discovery.native_worker import request_for, run_isolated

                request = request_for(provider)
            if request is not None:
                result = run_isolated({**request, "recovery": recovery}, call.stop, call.deadline)
            else:
                read = (
                    getattr(provider, "enumerate_for_recovery", provider.enumerate)
                    if recovery
                    else provider.enumerate
                )
                result = read()
        except BaseException as exc:
            call.future.set_exception(exc)
        else:
            call.future.set_result(result)

    def _request(self, provider, recovery):
        # Serialize registration with maintenance admission, including background
        # polls that do not have a scan Future. Never hold either lock during I/O.
        with getattr(self.sessions, "lock", nullcontext()), self.lock:
            if self.closing:
                raise DeviceError("枚举服务已关闭", "runtime_closing")
            if getattr(self.sessions, "maintenance_active", False):
                raise DeviceError("安装向导运行期间暂停枚举", "maintenance_busy")
            self.active = {name: call for name, call in self.active.items() if not call.future.done()}
            if provider.name in self.active or len(self.active) >= self.capacity:
                raise DeviceError("上一轮枚举仍在收尾，已跳过此来源", "enumeration_busy")
            call = _Call(time.monotonic() + self.timeout)
            # Detached metadata-only extensions must not block interpreter shutdown.
            # Native driver calls use child processes with dedicated handles.
            thread = threading.Thread(
                target=self._run, args=(provider, call, recovery), daemon=True, name="enumerate"
            )
            thread.start()
            self.active[provider.name] = call
            return call

    def collect(self, providers, cancelled, *, recovery=False):
        pending = {}
        for provider in providers:
            if cancelled.is_set():
                break
            try:
                call = self._request(provider, recovery)
            except DeviceError as exc:
                yield provider, (), exc
            else:
                pending[call.future] = provider, call
        while pending and not cancelled.is_set():
            done, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
            for f, (provider, call) in tuple(pending.items()):
                if cancelled.is_set():
                    break
                if f in done:
                    del pending[f]
                    try:
                        items = f.result()
                    except Exception as exc:
                        yield provider, (), exc
                    else:
                        yield provider, items, None
                elif time.monotonic() >= call.deadline:
                    del pending[f]
                    call.stop.set()
                    yield (
                        provider,
                        (),
                        DeviceError(f"{provider.name} 枚举超时，其他来源继续", "enumeration_timeout"),
                    )
        for _, call in pending.values():
            call.stop.set()

    def close(self):
        with self.lock:
            self.closing = True
            pending = [call for call in self.active.values() if not call.future.done()]
        for call in pending:
            call.stop.set()
        if pending:
            # The runtime retains the hardware gate if any driver remains active.
            wait([call.future for call in pending], timeout=1.0)
