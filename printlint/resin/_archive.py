"""The single-disk, non-ZIP64 subset used by SL1 jobs."""

from __future__ import annotations

import re
import stat
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

MAX_ARCHIVE_BYTES = 16 << 20
MAX_DIRECTORY_BYTES = 256 << 10
MAX_MEMBERS = 512
MAX_MEMBER_BYTES = 1 << 20
MAX_METADATA_BYTES = 64 << 10
MAX_EXPANDED_BYTES = 64 << 20

_END = struct.Struct("<4s4H2IH")
_CENTRAL = struct.Struct("<4s6H3I5H2I")
_LOCAL = struct.Struct("<4s5H3I2H")
_DESCRIPTOR = struct.Struct("<4s3I")


def inflate(data: bytes, size: int, *, raw: bool = False) -> bytes:
    """Require exactly one complete DEFLATE stream with a bounded output."""
    stream = zlib.decompressobj(-15 if raw else 15)
    try:
        result = stream.decompress(data, size + 1)
    except zlib.error as exc:
        raise ValueError("Invalid compressed stream") from exc
    if len(result) != size or not stream.eof or stream.unused_data or stream.unconsumed_tail:
        raise ValueError("Wrong expanded length, incomplete or trailing compressed stream")
    return result


def read_bytes(source: str | Path | bytes) -> bytes:
    if isinstance(source, bytes):
        data = source
    else:
        path = Path(source)
        if not path.is_file():
            raise ValueError("Expected a regular resin archive file")
        with path.open("rb") as file:
            data = file.read(MAX_ARCHIVE_BYTES + 1)
    if not _END.size <= len(data) <= MAX_ARCHIVE_BYTES:
        raise ValueError("Invalid resin archive size")
    return data


def _check_extra(extra: bytes) -> None:
    # Some older jobs include Unix timestamps and owner metadata.
    while extra:
        tag, size = struct.unpack_from("<HH", extra)
        if tag not in (0x5455, 0x7875) or size + 4 > len(extra):
            raise ValueError("Unsupported ZIP extra field")
        extra = extra[size + 4:]


@dataclass(frozen=True, slots=True)
class Member:
    payload: memoryview
    deflated: bool
    size: int
    crc: int

    def read(self) -> bytes:
        data = self.payload.tobytes()
        if self.deflated:
            data = inflate(data, self.size, raw=True)
        if len(data) != self.size or zlib.crc32(data) != self.crc:
            raise ValueError("ZIP member size or CRC mismatch")
        return data


def directory(data: bytes) -> dict[str, Member]:
    # ZipFile materializes the entire directory up front and can truncate
    # decompression at the claimed output size. Check both boundaries ourselves.
    try:
        return _directory(data)
    except struct.error as exc:
        raise ValueError("Truncated ZIP record") from exc


def _directory(data: bytes) -> dict[str, Member]:
    end = len(data) - _END.size
    signature, disk, start, entries, count, size, offset, comment = _END.unpack_from(data, end)
    if signature != b"PK\x05\x06" or disk or start or comment or not 0 < entries == count <= MAX_MEMBERS:
        raise ValueError("Invalid ZIP end record or member count")
    if not 0 < size <= MAX_DIRECTORY_BYTES or offset + size != end:
        raise ValueError("Invalid ZIP directory bounds")

    members: dict[str, Member] = {}
    names: set[str] = set()
    spans = []
    pos, total = offset, 0
    for _ in range(count):
        record = _CENTRAL.unpack_from(data, pos)
        sig, _, version, flags, method, time, date, crc, packed, length, n, extra, note, volume, _, attrs, local = record
        if sig != b"PK\x01\x02" or volume or note or (method, version) not in ((0, 10), (0, 20), (8, 20)):
            raise ValueError("Unsupported ZIP member")
        if flags & ~0x080E or (method == 0 and flags & 6):
            raise ValueError("Unsupported ZIP flags")
        if stat.S_IFMT(attrs >> 16) not in (0, stat.S_IFREG) or attrs & 0x18:
            raise ValueError("Expected regular ZIP files")
        pos += _CENTRAL.size
        if not 1 <= n <= 160 or extra > 256 or pos + n + extra > end:
            raise ValueError("Invalid ZIP directory entry length")
        name_bytes = data[pos:pos + n]
        name = name_bytes.decode("ascii")
        if not re.fullmatch(r"(?:thumbnail/)?[A-Za-z0-9][A-Za-z0-9._ -]*", name) or ".." in name:
            raise ValueError("Unsafe ZIP member name")
        if name.lower() in names:
            raise ValueError("Duplicate ZIP member")
        names.add(name.lower())
        pos += n
        _check_extra(data[pos:pos + extra])
        pos += extra

        limit = MAX_METADATA_BYTES if name.lower().endswith((".ini", ".json")) else MAX_MEMBER_BYTES
        total += length
        if not 0 < packed <= MAX_MEMBER_BYTES or not 0 < length <= limit or total > MAX_EXPANDED_BYTES:
            raise ValueError("ZIP member or total expansion exceeds budget")

        header = _LOCAL.unpack_from(data, local)
        if header[:6] != (b"PK\x03\x04", version, flags, method, time, date) or header[9] != n or header[10] > 256:
            raise ValueError("ZIP local header mismatch")
        filename = local + _LOCAL.size
        if data[filename:filename + n] != name_bytes:
            raise ValueError("ZIP local name mismatch")
        first = filename + n + header[10]
        last = first + packed
        stop = last
        if flags & 8:
            if header[6:9] != (0, 0, 0) or _DESCRIPTOR.unpack_from(data, last) != (b"PK\x07\x08", crc, packed, length):
                raise ValueError("ZIP data descriptor mismatch")
            stop += _DESCRIPTOR.size
        elif header[6:9] != (crc, packed, length):
            raise ValueError("ZIP local size or CRC mismatch")
        if stop > offset:
            raise ValueError("ZIP member overlaps directory")
        _check_extra(data[filename + n:first])
        spans.append((local, stop))
        members[name] = Member(memoryview(data)[first:last], method == 8, length, crc)

    cursor = 0
    for start, stop in sorted(spans):
        if start != cursor:
            raise ValueError("Overlapping ZIP entries or unaccounted data")
        cursor = stop
    if pos != end or cursor != offset:
        raise ValueError("Inconsistent ZIP directory length or count")
    return members
