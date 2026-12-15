"""Exercise the desktop updater against interrupted and inconsistent HTTP responses."""

import hashlib
import io
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from threading import Event
from urllib.error import HTTPError
from urllib.request import OpenerDirector

import pytest

from lab_control.deployment import software_update as sw
from lab_control.deployment import update_transfer

# An uneven size and non-repeating contents expose duplicated bytes at a range boundary.
PAYLOAD = hashlib.shake_256(b"synthetic installer").digest(1024 * 1024 + 211)


def _release(data=PAYLOAD):
    return sw.Release("1.2.3", "", len(data), hashlib.sha256(data).hexdigest())


class Response(io.BytesIO):
    def __init__(self, data, byte_range, *, cutoff=None, failure=None):
        start, end = byte_range if byte_range is not None else (0, len(data) - 1)
        assert 0 <= start <= end < len(data)
        self.status = 206 if byte_range is not None else 200
        self.headers = Message()
        self.headers["Content-Length"] = str(end - start + 1)
        if self.status == 206:
            self.headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        self.failure = failure
        stop = end + 1 if cutoff is None else min(end + 1, cutoff)
        super().__init__(data[start:stop])

    def read(self, size=-1):
        block = super().read(min(size, 64 * 1024) if size >= 0 else size)
        if not block and self.failure is not None:
            raise self.failure
        return block


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr(sw, "RETRY_DELAYS", (0, 0, 0))


def test_range_header_survives_https_asset_redirect_without_affecting_feed(monkeypatch):
    def capture(self, request, *args, **kwargs):
        return request

    monkeypatch.setattr(OpenerDirector, "open", capture)
    assert sw.open_url(sw.FEED).get_header("Range") is None
    request = sw.open_url(_release().url, byte_range=(147, 391))
    assert request.get_header("Range") == "bytes=147-391"
    redirect = sw.SecureRedirect()
    follow = redirect.redirect_request(request, None, 302, "", {}, "https://asset.example/setup.exe")
    assert follow.get_header("Range") == "bytes=147-391"
    with pytest.raises(ValueError, match="HTTPS"):
        redirect.redirect_request(request, None, 302, "", {}, "http://asset.example/setup.exe")


@pytest.mark.parametrize("failure", [None, ConnectionResetError(), TimeoutError()])
def test_near_complete_transfer_retries_only_missing_bytes(tmp_path, monkeypatch, failure):
    release = _release()
    cutoff = len(PAYLOAD) * 98 // 100
    requests = []

    def request(url, *, byte_range):
        assert url == release.url
        assert not (tmp_path / release.filename).exists()
        requests.append(byte_range)
        if len(requests) == 1:
            return Response(PAYLOAD, byte_range, cutoff=cutoff, failure=failure)
        return Response(PAYLOAD, byte_range)

    monkeypatch.setattr(sw, "open_url", request)
    progress = []
    target = sw.download_release(release, tmp_path, progress.append, Event())
    assert requests == [(0, release.size - 1), (cutoff, release.size - 1)]
    assert progress == sorted(progress) and progress[-1] == 100
    assert target == tmp_path / release.filename
    assert target.read_bytes() == PAYLOAD


def _cancel_partial(folder, monkeypatch):
    release = _release()
    cancel = Event()

    def progress(percent):
        if 0 < percent < 100:
            cancel.set()

    monkeypatch.setattr(sw, "open_url", lambda url, *, byte_range: Response(PAYLOAD, byte_range))
    with pytest.raises(ValueError, match="取消"):
        sw.download_release(release, folder, progress, cancel)
    assert cancel.is_set() and not (folder / release.filename).exists()
    return release


@pytest.mark.parametrize("ignore_range", [False, True])
def test_cancel_then_resume_handles_both_range_and_full_responses(tmp_path, monkeypatch, ignore_range):
    release = _cancel_partial(tmp_path, monkeypatch)
    assert 0 < sw.resume_percent(tmp_path, release) < 100
    requests = []

    def request(url, *, byte_range=None):
        requests.append(byte_range)
        return Response(PAYLOAD, None if ignore_range else byte_range)

    monkeypatch.setattr(sw, "open_url", request)
    target = sw.download_release(release, tmp_path, lambda _: None, Event())
    assert 0 < requests[0][0] < len(PAYLOAD)
    assert target.read_bytes() == PAYLOAD
    assert sw.resume_percent(tmp_path, release) is None


def test_same_filename_and_size_with_new_digest_must_not_reuse_prefix(tmp_path, monkeypatch):
    old = _cancel_partial(tmp_path, monkeypatch)
    replacement = b"!" * len(PAYLOAD)
    release = _release(replacement)
    assert release.filename == old.filename and release.size == old.size and release.sha256 != old.sha256
    requests = []

    def request(url, *, byte_range):
        requests.append(byte_range)
        return Response(replacement, byte_range)

    monkeypatch.setattr(sw, "open_url", request)
    target = sw.download_release(release, tmp_path, lambda _: None, Event())
    assert requests[0][0] == 0
    assert target.read_bytes() == replacement


@pytest.mark.parametrize("defect", ["missing", "start", "end", "total", "length", "hash"])
def test_invalid_range_or_digest_never_publishes_installer(tmp_path, monkeypatch, defect):
    release = _release()

    def request(url, *, byte_range):
        # Keep the body valid even for dishonest headers. A final SHA check alone would pass.
        data = b"?" * len(PAYLOAD) if defect == "hash" else PAYLOAD
        response = Response(data, byte_range)
        start, end = byte_range
        if defect == "missing":
            del response.headers["Content-Range"]
        elif defect == "length":
            response.headers.replace_header("Content-Length", str(end - start + 2))
        elif defect != "hash":
            start += int(defect == "start")
            end -= int(defect == "end")
            total = release.size + int(defect == "total")
            response.headers.replace_header("Content-Range", f"bytes {start}-{end}/{total}")
        return response

    monkeypatch.setattr(sw, "open_url", request)
    with pytest.raises((ValueError, OSError)):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert not (tmp_path / release.filename).exists()


def test_no_progress_exhausts_retries_without_hanging(tmp_path, monkeypatch):
    requests = []
    release = _release()

    def request(url, *, byte_range):
        requests.append(byte_range)
        assert len(requests) <= len(sw.RETRY_DELAYS) + 1
        return Response(PAYLOAD, byte_range, cutoff=0)

    monkeypatch.setattr(sw, "open_url", request)
    with pytest.raises((ValueError, OSError)):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert len(requests) > 1 and not (tmp_path / release.filename).exists()


def test_repeated_service_outage_preserves_prefix_for_later_retry(tmp_path, monkeypatch):
    release = _release()
    cutoff = 192_521
    requests = []

    def unavailable(url, *, byte_range):
        requests.append(byte_range)
        if len(requests) == 1:
            return Response(PAYLOAD, byte_range, cutoff=cutoff)
        assert len(requests) <= len(sw.RETRY_DELAYS) + 2
        raise HTTPError(url, 503, "Unavailable", Message(), io.BytesIO())

    monkeypatch.setattr(sw, "open_url", unavailable)
    with pytest.raises((ValueError, OSError)):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert len(requests) >= 3
    assert not (tmp_path / release.filename).exists()

    def recovered(url, *, byte_range):
        assert byte_range == (cutoff, release.size - 1)
        return Response(PAYLOAD, byte_range)

    monkeypatch.setattr(sw, "open_url", recovered)
    assert sw.download_release(release, tmp_path, lambda _: None, Event()).read_bytes() == PAYLOAD


def test_late_segment_arrives_first_and_middle_segment_breaks(tmp_path, monkeypatch):
    segment = 128 * 1024
    monkeypatch.setattr(update_transfer, "SEGMENT_BYTES", segment)
    monkeypatch.setattr(sw, "SEGMENT_BYTES", segment)
    release = _release()
    cutoff = segment + 61_123
    third_finished = Event()
    requested = []

    class ThirdSegment(Response):
        def close(self):
            super().close()
            third_finished.set()

    def request(url, *, byte_range):
        start, end = byte_range
        assert end - start < segment
        requested.append(start)
        if start == segment:
            # The complete third segment must not be appended ahead of the broken second one.
            assert third_finished.wait(5)
            return Response(PAYLOAD, byte_range, cutoff=cutoff)
        if start == 2 * segment:
            return ThirdSegment(PAYLOAD, byte_range)
        return Response(PAYLOAD, byte_range)

    monkeypatch.setattr(sw, "open_url", request)
    progress = []
    target = sw.download_release(release, tmp_path, progress.append, Event())
    assert requested.count(0) == 1 and cutoff in requested
    assert progress == sorted(progress) and progress[-1] == 100
    assert target.read_bytes() == PAYLOAD


def test_concurrent_call_cannot_modify_active_download(tmp_path, monkeypatch):
    release = _release()
    busy, finish = Event(), Event()

    def request(url, *, byte_range):
        assert not busy.is_set(), "second writer reached the network"
        busy.set()
        assert finish.wait(5)
        return Response(PAYLOAD, byte_range)

    monkeypatch.setattr(sw, "open_url", request)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(sw.download_release, release, tmp_path, lambda _: None, Event())
        try:
            assert busy.wait(5)
            with pytest.raises(ValueError, match="正在下载"):
                sw.download_release(release, tmp_path, lambda _: None, Event())
            assert not (tmp_path / release.filename).exists()
        finally:
            finish.set()
        target = first.result(timeout=5)
    assert target.read_bytes() == PAYLOAD
    assert sw.download_release(release, tmp_path, lambda _: None, Event()) == target


def test_cancellation_interrupts_backoff_before_next_request(tmp_path, monkeypatch):
    release = _release()
    cancelled = Event()
    messages = []
    waits = []

    def request(url, *, byte_range):
        assert not waits
        raise ConnectionResetError()

    def cancel_during_wait(seconds):
        waits.append(seconds)
        cancelled.set()
        return True

    monkeypatch.setattr(sw, "open_url", request)
    monkeypatch.setattr(sw, "RETRY_DELAYS", (30,))
    monkeypatch.setattr(cancelled, "wait", cancel_during_wait)
    with pytest.raises(ValueError, match="取消"):
        sw.download_release(release, tmp_path, lambda _: None, cancelled, retry=messages.append)
    assert waits == [30] and len(messages) == 1
    assert not (tmp_path / release.filename).exists()


def test_damaged_saved_prefix_is_discarded_before_fresh_retry(tmp_path, monkeypatch):
    release = _cancel_partial(tmp_path, monkeypatch)
    (partial,) = tmp_path.glob("*.part")
    with partial.open("r+b") as file:
        file.write(b"corrupt")
    with pytest.raises(ValueError, match="SHA-256"):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert sw.resume_percent(tmp_path, release) is None
    assert not (tmp_path / release.filename).exists()
    target = sw.download_release(release, tmp_path, lambda _: None, Event())
    assert target.read_bytes() == PAYLOAD


def test_full_response_that_also_breaks_does_not_erase_longer_checkpoint(tmp_path, monkeypatch):
    release = _cancel_partial(tmp_path, monkeypatch)
    (partial,) = tmp_path.glob("*.part")
    saved = partial.read_bytes()
    requests = []

    def unavailable(url, *, byte_range):
        requests.append(byte_range)
        return Response(PAYLOAD, None, cutoff=len(saved) // 2)

    monkeypatch.setattr(sw, "open_url", unavailable)
    with pytest.raises(ValueError, match="重试"):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert len(requests) == len(sw.RETRY_DELAYS) + 1
    assert all(start == len(saved) for start, end in requests)
    assert partial.read_bytes() == saved


def test_cancel_stalled_initial_request_releases_writer_before_network_returns(tmp_path, monkeypatch):
    release = _release()
    cancel, started, finish, exited = Event(), Event(), Event(), Event()

    def stalled(url, *, byte_range):
        started.set()
        assert finish.wait(6)
        exited.set()
        return Response(PAYLOAD, byte_range)

    monkeypatch.setattr(sw, "open_url", stalled)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(sw.download_release, release, tmp_path, lambda _: None, cancel)
        try:
            assert started.wait(5)
            cancel.set()
            with pytest.raises(ValueError, match="取消"):
                job.result(timeout=2)
            assert not (tmp_path / release.filename).exists()
            monkeypatch.setattr(sw, "open_url", lambda url, *, byte_range: Response(PAYLOAD, byte_range))
            target = sw.download_release(release, tmp_path, lambda _: None, Event())
        finally:
            finish.set()
        assert exited.wait(2)
    assert target.read_bytes() == PAYLOAD and not list(tmp_path.glob("*.part"))


def test_resume_rejects_hard_link_to_unrelated_file(tmp_path, monkeypatch):
    release = _cancel_partial(tmp_path, monkeypatch)
    (partial,) = tmp_path.glob("*.part")
    original = tmp_path / "user-notes.txt"
    original.write_bytes(b"preserve these notes")
    partial.unlink()
    partial.hardlink_to(original)
    monkeypatch.setattr(sw, "open_url", lambda *a, **kw: pytest.fail("unexpected network request"))
    with pytest.raises(ValueError, match="链接"):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert original.read_bytes() == b"preserve these notes"


@pytest.mark.parametrize("invalid", ["different", "encoded"])
def test_full_response_rejects_wrong_prefix_or_encoding(tmp_path, monkeypatch, invalid):
    release = _cancel_partial(tmp_path, monkeypatch)

    def request(url, *, byte_range):
        if invalid == "different":
            return Response(b"!" * release.size, None)
        response = Response(PAYLOAD, None)
        response.headers["Content-Encoding"] = "gzip"
        return response

    monkeypatch.setattr(sw, "open_url", request)
    with pytest.raises(ValueError):
        sw.download_release(release, tmp_path, lambda _: None, Event())
    assert not (tmp_path / release.filename).exists()
    assert (sw.resume_percent(tmp_path, release) is None) == (invalid == "different")
