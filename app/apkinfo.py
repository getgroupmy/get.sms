"""Read package, versionCode and versionName from an APK's AndroidManifest.xml.

The manifest inside an APK is Android's binary XML (AXML). Only what in-app
updates need is read: the <manifest> element's attributes. Pure Python, no
Android tools. Attributes are found by name, or by their framework resource
id when a build strips the names.
"""
from __future__ import annotations

import struct
import zipfile
from pathlib import Path

RES_STRING_POOL, RES_XML_RESOURCE_MAP, RES_XML_START_ELEMENT = 0x0001, 0x0180, 0x0102
TYPE_STRING, TYPE_INT_DEC, TYPE_INT_HEX = 0x03, 0x10, 0x11
ATTR_VERSION_CODE, ATTR_VERSION_NAME = 0x0101021B, 0x0101021C
UTF8_FLAG = 0x100


class ApkInfoError(ValueError):
    pass


def _strings(buf: bytes, start: int) -> list[str]:
    _, header_size, _ = struct.unpack_from("<HHI", buf, start)
    count, _styles, flags, strings_start, _ = struct.unpack_from("<IIIII", buf, start + 8)
    offsets = struct.unpack_from(f"<{count}I", buf, start + header_size)
    base = start + strings_start
    out = []
    for off in offsets:
        p = base + off
        if flags & UTF8_FLAG:
            n = buf[p]
            p += 2 if n & 0x80 else 1  # length in UTF-16 units, skipped
            n = buf[p]
            if n & 0x80:
                n = ((n & 0x7F) << 8) | buf[p + 1]
                p += 1
            p += 1
            out.append(buf[p:p + n].decode("utf-8", errors="replace"))
        else:
            (n,) = struct.unpack_from("<H", buf, p)
            p += 2
            if n & 0x8000:
                (lo,) = struct.unpack_from("<H", buf, p)
                n = ((n & 0x7FFF) << 16) | lo
                p += 2
            out.append(buf[p:p + n * 2].decode("utf-16-le", errors="replace"))
    return out


def manifest_info(axml: bytes) -> dict:
    """{package, version_code, version_name} from a binary AndroidManifest.xml."""
    if len(axml) < 8 or struct.unpack_from("<H", axml, 0)[0] != 0x0003:
        raise ApkInfoError("not a binary AndroidManifest.xml")
    pos = struct.unpack_from("<H", axml, 2)[0]
    strings: list[str] = []
    res_ids: tuple[int, ...] = ()
    while pos + 8 <= len(axml):
        ctype, header_size, size = struct.unpack_from("<HHI", axml, pos)
        if size < 8:
            break
        if ctype == RES_STRING_POOL:
            strings = _strings(axml, pos)
        elif ctype == RES_XML_RESOURCE_MAP:
            res_ids = struct.unpack_from(f"<{(size - header_size) // 4}I", axml, pos + header_size)
        elif ctype == RES_XML_START_ELEMENT:
            ext = pos + header_size
            _ns, name_idx, attr_start, attr_size, attr_count = struct.unpack_from("<IIHHH", axml, ext)
            if 0 <= name_idx < len(strings) and strings[name_idx] == "manifest":
                info: dict = {}
                for i in range(attr_count):
                    a = ext + attr_start + i * attr_size
                    _ans, aname, raw, _vsize, _r0, dtype, data = struct.unpack_from("<IIIHBBI", axml, a)
                    name = strings[aname] if aname < len(strings) else ""
                    rid = res_ids[aname] if aname < len(res_ids) else 0
                    sval = strings[raw] if raw != 0xFFFFFFFF and raw < len(strings) else (
                        strings[data] if dtype == TYPE_STRING and data < len(strings) else None)
                    if name == "versionCode" or rid == ATTR_VERSION_CODE:
                        info["version_code"] = data if dtype in (TYPE_INT_DEC, TYPE_INT_HEX) else int(sval or 0)
                    elif name == "versionName" or rid == ATTR_VERSION_NAME:
                        info["version_name"] = sval
                    elif name == "package":
                        info["package"] = sval
                if "version_code" not in info:
                    raise ApkInfoError("the manifest has no versionCode")
                return info
        pos += size
    raise ApkInfoError("no <manifest> element")


def read(apk_path: Path | str) -> dict:
    with zipfile.ZipFile(apk_path) as z:
        return manifest_info(z.read("AndroidManifest.xml"))


# --- the signing certificate (APK Signature Scheme v2 / v3) -------------------------------------------
APK_SIG_MAGIC = b"APK Sig Block 42"
SIG_V2, SIG_V3 = 0x7109871A, 0xF05368C0


def _lp(buf: bytes, pos: int) -> tuple[bytes, int]:
    """A uint32-length-prefixed field at pos: (its bytes, the position after it)."""
    (n,) = struct.unpack_from("<I", buf, pos)
    if pos + 4 + n > len(buf):
        raise ApkInfoError("truncated signing block")
    return buf[pos + 4:pos + 4 + n], pos + 4 + n


def _signing_block(data: bytes) -> bytes:
    eocd = data.rfind(b"PK\x05\x06", max(0, len(data) - 65_557))
    if eocd < 0:
        raise ApkInfoError("not a zip file")
    (cd_offset,) = struct.unpack_from("<I", data, eocd + 16)
    if data[cd_offset - 16:cd_offset] != APK_SIG_MAGIC:
        raise ApkInfoError("no APK Signing Block (signed with v1 only?)")
    (size,) = struct.unpack_from("<Q", data, cd_offset - 24)
    start = cd_offset - size - 8
    return data[start + 8:cd_offset - 24]  # the id-value pairs


def cert_sha256(apk_path: Path | str) -> str:
    """SHA-256 of the APK's (first) signing certificate, lower-case hex, as apksigner prints it."""
    import hashlib
    data = Path(apk_path).read_bytes()
    pairs = _signing_block(data)
    pos, found = 0, {}
    while pos + 12 <= len(pairs):
        (n,) = struct.unpack_from("<Q", pairs, pos)
        (pid,) = struct.unpack_from("<I", pairs, pos + 8)
        found[pid] = pairs[pos + 12:pos + 8 + n]
        pos += 8 + n
    block = found.get(SIG_V3) or found.get(SIG_V2)
    if block is None:
        raise ApkInfoError("no v2/v3 signature")
    signers, _ = _lp(block, 0)
    signer, _ = _lp(signers, 0)
    signed_data, _ = _lp(signer, 0)
    _digests, p = _lp(signed_data, 0)
    certs, _ = _lp(signed_data, p)
    cert, _ = _lp(certs, 0)
    return hashlib.sha256(cert).hexdigest()
