"""Write a minimal binary AndroidManifest.xml (AXML), as aapt2 does, for test APKs."""
import struct


def manifest(package: str, version_code: int, version_name: str) -> bytes:
    strings = ["versionCode", "versionName", "package", "manifest", package, version_name]
    # String pool (UTF-16).
    offsets, data = [], b""
    for s in strings:
        offsets.append(len(data))
        enc = s.encode("utf-16-le")
        data += struct.pack("<H", len(s)) + enc + b"\x00\x00"
    data += b"\x00" * (-len(data) % 4)
    hdr = 28
    strings_start = hdr + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 0x0001, hdr, strings_start + len(data), len(strings), 0, 0, strings_start, 0)
    pool += struct.pack(f"<{len(strings)}I", *offsets) + data
    # Resource map: the first two strings are framework attributes.
    resmap = struct.pack("<HHI", 0x0180, 8, 16) + struct.pack("<II", 0x0101021B, 0x0101021C)
    # <manifest versionCode=.. versionName=.. package=..>
    attrs = [  # ns, name, raw, size, res0, type, data
        (0xFFFFFFFF, 0, 0xFFFFFFFF, 8, 0, 0x10, version_code),
        (0xFFFFFFFF, 1, 5, 8, 0, 0x03, 5),
        (0xFFFFFFFF, 2, 4, 8, 0, 0x03, 4),
    ]
    body = struct.pack("<IIHHHHHH", 0xFFFFFFFF, 3, 20, 20, len(attrs), 0, 0, 0)
    body += b"".join(struct.pack("<IIIHBBI", *a) for a in attrs)
    start = struct.pack("<HHIII", 0x0102, 16, 16 + len(body), 1, 0xFFFFFFFF) + body
    chunks = pool + resmap + start
    return struct.pack("<HHI", 0x0003, 8, 8 + len(chunks)) + chunks
