"""The get.sms Gateway APK that phones install, kept by this server.

It is served at /app/getsms-gateway.apk and offered on the /app page (a QR code
to scan with the phone, and a download button for the phone itself). An owner
uploads it in the console (Phones → Gateway app), or the server fetches it from
SMS_APK_SOURCE_URL (the GitHub "gateway-latest" release, once it is published).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import segno

from . import apkinfo
from .config import get_settings

PACKAGE = "my.getgroup.getsms_gateway"  # the Gateway app: any other app is refused
FILENAME = "getsms-gateway.apk"
MAX_BYTES = 300 * 1024 * 1024  # a debug build is ~150 MB, a release build ~20 MB
MEDIA_TYPE = "application/vnd.android.package-archive"


class ApkError(ValueError):
    pass


def _dir() -> Path:
    d = get_settings().data_dir / "apk"
    d.mkdir(parents=True, exist_ok=True)
    return d


def path() -> Path:
    return _dir() / FILENAME


def info() -> dict | None:
    p, meta = path(), _dir() / "apk.json"
    if not p.exists():
        return None
    out = {"size": p.stat().st_size}
    try:
        out |= json.loads(meta.read_text())
    except (OSError, ValueError):
        pass
    return out


def _check(tmp: Path) -> None:
    """An APK is a zip with an AndroidManifest.xml: refuse anything else."""
    try:
        with zipfile.ZipFile(tmp) as z:
            names = set(z.namelist())
    except zipfile.BadZipFile as exc:
        raise ApkError("not an APK (not a zip file)") from exc
    if "AndroidManifest.xml" not in names or not any(n.endswith(".dex") for n in names):
        raise ApkError("not an Android app (no AndroidManifest.xml or code)")


def _install(tmp: Path, source: str, by: str | None, extra: dict | None = None) -> dict:
    """extra: what the APK was built from (commit, gateway tree, run), when known."""
    _check(tmp)
    try:
        man = apkinfo.read(tmp)
    except (apkinfo.ApkInfoError, KeyError, ValueError) as exc:
        raise ApkError(f"cannot read the app's version: {exc}") from exc
    if man.get("package") != PACKAGE:
        raise ApkError(f"this is {man.get('package') or 'an unknown app'}, not the get.sms Gateway ({PACKAGE})")
    try:  # the signing key: phones signed with another key cannot install it (needs_reinstall)
        man["cert_sha256"] = apkinfo.cert_sha256(tmp)
    except (apkinfo.ApkInfoError, OSError, ValueError, IndexError):
        man["cert_sha256"] = None
    h = hashlib.sha256()
    with tmp.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    meta = {"sha256": h.hexdigest(), "source": source, "by": by,
            "uploaded_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "version_code": man["version_code"], "version_name": man.get("version_name"),
            "cert_sha256": man["cert_sha256"], **(extra or {})}
    os.replace(tmp, path())  # atomic: a phone downloading meanwhile gets the old or the new file whole
    (_dir() / "apk.json").write_text(json.dumps(meta))
    return info() or {}


def _tempfile() -> Path:
    fd, name = tempfile.mkstemp(dir=_dir(), suffix=".part")
    os.close(fd)
    return Path(name)


async def save_upload(chunks, by: str | None) -> dict:  # noqa: ANN001 - an async iterator of bytes
    tmp = _tempfile()
    size = 0
    try:
        with tmp.open("wb") as fh:
            async for chunk in chunks:
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ApkError(f"too large (over {MAX_BYTES // (1024 * 1024)} MB)")
                fh.write(chunk)
        if size == 0:
            raise ApkError("empty file")
        return _install(tmp, "upload", by)
    finally:
        tmp.unlink(missing_ok=True)


def fetch(by: str | None) -> dict:
    """Download the APK from SMS_APK_SOURCE_URL (the GitHub release)."""
    url = get_settings().apk_source_url
    if not url:
        raise ApkError("no SMS_APK_SOURCE_URL set")
    tmp = _tempfile()
    try:
        size = 0
        with httpx.stream("GET", url, follow_redirects=True, timeout=120) as r:
            if r.status_code == 404:
                raise ApkError("not published there yet: the Gateway app workflow publishes it once the "
                               "release signing key is in the repository's secrets; upload an APK instead")
            if r.status_code >= 400:
                raise ApkError(f"download failed: HTTP {r.status_code}")
            with tmp.open("wb") as fh:
                for chunk in r.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ApkError("too large")
                    fh.write(chunk)
        return _install(tmp, url, by)
    except httpx.HTTPError as exc:
        raise ApkError(f"download failed: {type(exc).__name__}") from exc
    finally:
        tmp.unlink(missing_ok=True)


def remove() -> None:
    path().unlink(missing_ok=True)
    (_dir() / "apk.json").unlink(missing_ok=True)


def qr_svg(url: str) -> str:
    """A QR code for url, as inline SVG: black on white in light and dark mode, which scans best."""
    return segno.make(url, error="m").svg_inline(scale=6, border=3, dark="#000", light="#fff", omitsize=True)


def qr_svg_file(url: str) -> str:
    """The same QR as a standalone SVG file (with its namespace, so an <img> shows it)."""
    import io
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", scale=6, border=3, dark="#000", light="#fff",
                                    xmldecl=False, omitsize=True)
    return buf.getvalue().decode()
