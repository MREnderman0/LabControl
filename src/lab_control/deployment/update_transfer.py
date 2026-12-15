"""Bounded HTTP ranges for the signed desktop installer. Only the caller writes to disk."""

from __future__ import annotations

import ssl
from collections import deque
from http.client import HTTPException, IncompleteRead
from queue import Empty, Full, Queue
from threading import BoundedSemaphore, Event, Thread
from urllib.error import HTTPError, URLError

SEGMENT_BYTES = 2 * 1024 * 1024
READ_BYTES = 64 * 1024
MAX_REQUESTS = 4
_network_slots = BoundedSemaphore(MAX_REQUESTS)


class InterruptedDownload(Exception):
    """Only transport failures may retry. Never retry local I/O or invalid metadata."""


def check_cancelled(cancelled):
    if cancelled.is_set():
        raise ValueError("下载已取消")


def _read_range(opener, release, start, end, cancelled, stopped, *, speculative=False):
    """A full response to a range request is a replacement, never a suffix."""
    if stopped.is_set():
        return
    check_cancelled(cancelled)
    try:
        with opener(release.url, byte_range=(start, end)) as response:
            headers = response.headers
            if headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("安装包不支持压缩传输")
            if response.status == 206:
                if headers.get("Content-Range") != f"bytes {start}-{end}/{release.size}":
                    raise ValueError("安装包分段范围与请求不一致")
            elif response.status == 200 and not headers.get("Content-Range"):
                if speculative:
                    # Do not buffer a whole installer in a speculative worker.
                    raise InterruptedDownload("更新源不再支持分段下载")
                start, end = 0, release.size - 1
            else:
                raise ValueError("更新源未返回有效安装包")
            expected = end - start + 1
            length = headers.get("Content-Length")
            if length is not None and length != str(expected):
                raise ValueError("安装包响应长度与请求不一致")
            offset = start
            while not stopped.is_set():
                check_cancelled(cancelled)
                try:
                    # Read one extra byte at the boundary to reject oversized responses
                    # even when the server omitted Content-Length.
                    data = response.read(min(READ_BYTES, end + 2 - offset))
                except IncompleteRead as exc:
                    data = exc.partial
                    if not data:
                        raise
                if not data:
                    if offset != end + 1:
                        raise InterruptedDownload("安装包传输提前结束")
                    return
                if offset + len(data) > end + 1:
                    raise ValueError("安装包数据超出请求范围")
                yield offset, data
                offset += len(data)
    except HTTPError as exc:
        exc.close()
        if exc.code not in (408, 429, 500, 502, 503, 504):
            raise
        raise InterruptedDownload(f"更新源暂时不可用（HTTP {exc.code}）") from exc
    except (HTTPException, OSError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise ValueError("更新源证书验证失败") from exc
        raise InterruptedDownload("连接中断或超时") from exc


def _prefetch(blocks, queue, stopped):
    # A server may ignore Range and send the entire file on the first request.
    # Bound that queue too and never wait on an abandoned consumer.
    def send(item):
        while not stopped.is_set():
            try:
                queue.put(item, timeout=0.1)
                return
            except Full:
                continue

    while not _network_slots.acquire(timeout=0.1):
        if stopped.is_set():
            return
    try:
        for block in blocks:
            send(block)
    except Exception as exc:
        send(exc)
    else:
        send(None)
    finally:
        _network_slots.release()


def _consume(queue, cancelled):
    while True:
        check_cancelled(cancelled)
        try:
            item = queue.get(timeout=0.1)
        except Empty:
            continue
        if item is None:
            return
        if isinstance(item, Exception):
            raise item
        yield item


def ordered_blocks(opener, release, start, cancelled):
    """Probe range support before reading ahead. Bound queued data to four 2 MiB segments."""
    stopped = Event()
    pending: deque[Queue] = deque()

    def request(begin, end, *, speculative):
        blocks = _read_range(opener, release, begin, end, cancelled, stopped, speculative=speculative)
        queue: Queue = Queue(maxsize=SEGMENT_BYTES // READ_BYTES + 1)
        Thread(target=_prefetch, args=(blocks, queue, stopped), name="update-range", daemon=True).start()
        return queue

    try:
        end = min(start + SEGMENT_BYTES, release.size) - 1
        # Even the very first connection may stall in DNS, TLS or a slow read.
        for offset, data in _consume(request(start, end, speculative=False), cancelled):
            yield offset, data
            start = offset + len(data)
        while pending or start < release.size:
            check_cancelled(cancelled)
            while len(pending) < MAX_REQUESTS and start < release.size:
                end = min(start + SEGMENT_BYTES, release.size) - 1
                pending.append(request(start, end, speculative=True))
                start = end + 1
            # Readers finish out of order. Keep the durable file a gap-free prefix at all times.
            yield from _consume(pending.popleft(), cancelled)
    finally:
        stopped.set()
