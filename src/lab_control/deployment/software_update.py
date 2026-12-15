"""Signed Graphite releases distributed by the public Tencent CNB repository."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
from contextlib import closing
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from lab_control import __version__
from lab_control.deployment.update_transfer import (
    SEGMENT_BYTES,
    InterruptedDownload,
    check_cancelled,
    ordered_blocks,
)
from lab_control.domain.instruments import DeviceError
from lab_control.file_lease import FileLease

VERSION = __version__
REPOSITORY = "https://cnb.cool/mrenderman-sciagent/LabControl"
FEED = REPOSITORY + "/-/git/raw/main/updates/graphite/windows-x64.json"
PUBLIC_KEY = "66a283a85cfe6f71b35b598384f174b2b93cf8065285a4031bc9814e3282fedc"
MAX_BYTES = 512 * 1024 * 1024
RETRY_DELAYS = (1, 2, 4, 8)


def version_key(version):
    match = re.fullmatch(r"([0-9]{1,5})\.([0-9]{1,5})\.([0-9]{1,5})(?:-graphite\.([0-9]{1,6}))?", version)
    if not match:
        raise ValueError("更新版本号无效")
    major, minor, patch, legacy_revision = match.groups()
    return int(major), int(minor), int(patch), legacy_revision is None, int(legacy_revision or 0)


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    size: int
    sha256: str

    @property
    def artifact(self):
        """Release notes may change independently of an already verified package."""
        return self.version, self.size, self.sha256

    @property
    def filename(self):
        suffix = "-windows-x64" if "-graphite." in self.version else ""
        return f"LabControl-{self.version}{suffix}-setup.exe"

    @property
    def url(self):
        return f"{REPOSITORY}/-/releases/download/v{self.version}/{self.filename}"


def manifest_message(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def verify_manifest(content, public_key=None):
    envelope = json.loads(content)
    try:
        payload = envelope["release"]
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key or PUBLIC_KEY))
        key.verify(base64.b64decode(envelope["signature"], validate=True), manifest_message(payload))
        if payload["schema"] != 1 or payload["target"] != "windows-x64":
            raise ValueError("更新清单与当前平台不兼容")
        release = Release(payload["version"], payload["notes"], payload["bytes"], payload["sha256"])
        version_key(release.version)
        if (
            type(release.size) is not int
            or not 0 < release.size <= MAX_BYTES
            or not isinstance(release.notes, str)
            or not re.fullmatch("[0-9a-f]{64}", release.sha256)
        ):
            raise ValueError("更新清单的安装包信息无效")
        return release
    except (KeyError, TypeError, InvalidSignature) as exc:
        raise ValueError("更新清单签名或内容无效") from exc


class SecureRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme != "https":
            raise ValueError("更新下载要求 HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, *, byte_range=None):
    headers = {"User-Agent": "LabControl-Updater", "Cache-Control": "no-cache", "Accept-Encoding": "identity"}
    if byte_range is not None:
        start, end = byte_range
        headers["Range"] = f"bytes={start}-{end}"
    return build_opener(ProxyHandler({}), SecureRedirect()).open(Request(url, headers=headers), timeout=20)


def check_release():
    try:
        with open_url(FEED) as response:
            content = response.read(65537)
    except HTTPError as exc:
        if exc.code == 404:
            raise ValueError("腾讯石墨版频道尚未发布更新清单") from exc
        raise
    if len(content) > 65536:
        raise ValueError("更新清单过大")
    return verify_manifest(content)


def verify_file(path, release):
    if path.stat().st_size != release.size:
        raise ValueError("安装包长度与更新清单不一致")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != release.sha256:
        raise ValueError("安装包 SHA-256 校验失败")


def _partial_path(folder, release):
    return folder / f"{release.filename}.{release.size}.{release.sha256}.part"


def _cache_size(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_junction():
        raise ValueError("更新缓存中存在链接或异常文件，请检查缓存目录")
    return info.st_size


def resume_percent(folder, release):
    """A progress hint only. Trust the cached bytes only after verifying the entire file."""
    try:
        saved = _cache_size(_partial_path(folder, release))
    except (OSError, ValueError):
        return None
    if saved and saved <= release.size:
        return min(99, saved * 100 // release.size)
    return None


def _transfer(release, output, progress, cancelled, retry):
    # Limit failures per segment AND over the whole job, including slow trickles of data.
    failed_segment, attempts, total = -1, 0, 0
    while output.tell() < release.size:
        check_cancelled(cancelled)
        try:
            with closing(ordered_blocks(open_url, release, output.tell(), cancelled)) as blocks:
                for offset, data in blocks:
                    check_cancelled(cancelled)
                    if offset < output.tell():
                        # A 200 response started from zero. Verify the overlapping bytes
                        # without losing a longer checkpoint if this transfer also breaks.
                        saved = output.tell()
                        overlap = min(saved - offset, len(data))
                        output.seek(offset)
                        matches = output.read(overlap) == data[:overlap]
                        output.seek(saved)
                        if not matches:
                            raise _InvalidPrefix("下载内容与已保存的部分不一致，请重新下载。")
                        if overlap == len(data):
                            continue
                        offset += overlap
                        data = data[overlap:]
                    if offset != output.tell():
                        raise ValueError("安装包下载位置不连续")
                    output.write(data)
                    progress(min(99, output.tell() * 100 // release.size))
            return
        except InterruptedDownload as exc:
            check_cancelled(cancelled)
            segment = output.tell() // SEGMENT_BYTES
            if failed_segment != segment:
                failed_segment, attempts = segment, 0
            if attempts >= len(RETRY_DELAYS) or total >= 12:
                raise ValueError(f"{exc}，自动重试未成功，请稍后重试。") from exc
            delay = RETRY_DELAYS[attempts]
            total += 1
            attempts += 1
            if retry:
                retry(f"{exc}，{delay} 秒后自动重试（{attempts}/{len(RETRY_DELAYS)}）。")
            if cancelled.wait(delay):
                check_cancelled(cancelled)


class _InvalidPrefix(ValueError):
    pass


def download_release(release, folder, progress, cancelled, *, retry=None):
    """Resume only this signed artifact and expose an executable only after full SHA-256 verification."""
    check_cancelled(cancelled)
    version_key(release.version)
    if (
        type(release.size) is not int
        or not 0 < release.size <= MAX_BYTES
        or not re.fullmatch("[0-9a-f]{64}", release.sha256)
    ):
        raise ValueError("更新清单的安装包信息无效")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / release.filename
    partial = _partial_path(folder, release)
    lock = folder / (release.filename + ".lock")
    _cache_size(lock)
    try:
        lease = FileLease(lock)
    except DeviceError as exc:
        raise ValueError("另一个窗口正在下载这个版本，请稍后重试。") from exc
    with closing(lease):
        if _cache_size(target) is not None:
            try:
                verify_file(target, release)
            except ValueError:
                pass
            else:
                check_cancelled(cancelled)
                progress(100)
                return target
        saved = _cache_size(partial)
        if saved is not None and saved > release.size:
            partial.unlink()
            saved = None
        try:
            with partial.open("x+b" if saved is None else "r+b") as output:
                if saved:
                    output.seek(saved)
                    progress(min(99, saved * 100 // release.size))
                _transfer(release, output, progress, cancelled, retry)
        except _InvalidPrefix:
            partial.unlink(missing_ok=True)
            raise
        check_cancelled(cancelled)
        try:
            verify_file(partial, release)
        except ValueError:
            partial.unlink(missing_ok=True)
            raise
        check_cancelled(cancelled)
        os.replace(partial, target)
        progress(100)
        return target
