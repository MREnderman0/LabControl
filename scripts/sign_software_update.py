"""Manage the per-user Windows signing key and sign a verified release installer."""

import argparse
import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from release_gate import verify_installer

from lab_control.deployment.software_update import PUBLIC_KEY, VERSION, Release, manifest_message


class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def protect(data, *, decrypt=False):
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, result = Blob(len(data), buffer), Blob()
    api = ctypes.windll.crypt32
    call = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not call(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--init-key", action="store_true")
    action.add_argument("--prerelease", action="store_true", help="Sign only a checked online prerelease")
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--smoke-report", type=Path)
    parser.add_argument("--notes", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not args.init_key:
        if not (args.installer and args.bundle and args.smoke_report and args.notes and args.output):
            parser.error("Provide release installer, bundle, smoke report, UTF-8 notes and output")
        if args.installer.name != Release(VERSION, "", 0, "").filename:
            parser.error("Installer name must match the desktop release")
        try:
            digest = verify_installer(
                args.installer, args.bundle, args.smoke_report, VERSION, prerelease=args.prerelease
            )
            notes = args.notes.read_text("utf-8")
            if args.prerelease and "预发布" not in notes.split("\n", 1)[0]:
                parser.error("Identify the prerelease in the first line of the update notes")
        except (OSError, ValueError, KeyError) as exc:
            parser.error(str(exc))
    secret = Path(os.environ["LOCALAPPDATA"]) / "LabControlPublisher" / "graphite.key.dpapi"
    if args.init_key:
        secret.parent.mkdir(parents=True, exist_ok=True)
        if not secret.exists():
            key = Ed25519PrivateKey.generate()
            with secret.open("xb") as stream:
                stream.write(protect(key.private_bytes_raw()))
    key = Ed25519PrivateKey.from_private_bytes(protect(secret.read_bytes(), decrypt=True))
    public = key.public_key().public_bytes_raw().hex()
    if args.init_key:
        print(public)
        return
    if public != PUBLIC_KEY:
        parser.error("Signing key must match the pinned desktop key")
    payload = dict(
        schema=1,
        target="windows-x64",
        version=VERSION,
        notes=notes,
        bytes=args.installer.stat().st_size,
        sha256=digest,
    )
    signature = base64.b64encode(key.sign(manifest_message(payload))).decode("ascii")
    args.output.write_text(
        json.dumps(dict(release=payload, signature=signature), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
