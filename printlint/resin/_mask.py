"""Bounded, single-channel SL1 layer masks."""

from __future__ import annotations

import struct
import zlib
from io import BytesIO

from PIL import Image

from ._archive import inflate

MAX_PIXELS = 5_000_000
MAX_TOTAL_PIXELS = 1_200_000_000
MAX_CHUNKS = 64
_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def mask_size(png: bytes, count: int) -> tuple[int, int]:
    """Check the whole stack's budget before decoding the first image."""
    if len(png) < 33 or not png.startswith(_SIGNATURE + b"\0\0\0\rIHDR"):
        raise ValueError("Invalid PNG header")
    width, height = struct.unpack_from(">II", png, 16)
    if png[24:29] != b"\x08\0\0\0\0":
        raise ValueError("Expected non-interlaced 8-bit grayscale PNG")
    if not (0 < width <= 4096 and 0 < height <= 4096) or width * height > MAX_PIXELS:
        raise ValueError("Invalid PNG dimensions or pixel budget exceeded")
    if width * height * count > MAX_TOTAL_PIXELS:
        raise ValueError("Total pixel budget exceeded")
    return width, height


def decode_mask(png: bytes, size: tuple[int, int]) -> Image.Image:
    if mask_size(png, 1) != size:
        raise ValueError("Inconsistent layer mask dimensions")
    # Verify every chunk, but never send compressed text or colour profiles
    # to a decoder. The selected mask is the stored grayscale channel.
    pos = 8
    core = [_SIGNATURE]
    parts: list[bytes] = []
    previous = b""
    for _ in range(MAX_CHUNKS):
        if pos + 12 > len(png):
            raise ValueError("Truncated PNG")
        length, tag = struct.unpack_from(">I4s", png, pos)
        end = pos + length + 12
        if end > len(png) or zlib.crc32(png[pos + 4:end - 4]) != int.from_bytes(png[end - 4:end], "big"):
            raise ValueError("Invalid PNG chunk length or CRC")
        if tag == b"IDAT":
            if parts and previous != tag:
                raise ValueError("Non-contiguous PNG image data")
            parts.append(png[pos + 8:end - 4])
        elif tag == b"IEND":
            if length or not parts or end != len(png):
                raise ValueError("Invalid PNG end or trailing data")
            core.append(png[pos:end])
            break
        elif pos != 8 and tag not in (b"zTXt", b"iCCP", b"bKGD", b"pHYs", b"tIME", b"tEXt"):
            raise ValueError("Unsupported PNG chunk")
        if pos == 8 or tag == b"IDAT":
            core.append(png[pos:end])
        previous, pos = tag, end
    else:
        raise ValueError("PNG chunk budget exceeded")

    width, height = size
    rows = inflate(b"".join(parts), (width + 1) * height)
    filters = rows[::width + 1]
    if max(filters) > 4:
        raise ValueError("Invalid PNG row filter")
    if not any(filters):
        # The reviewed writer uses unfiltered rows. Skip each row's filter byte.
        return Image.frombytes("L", size, rows[1:], "raw", "L", width + 1)
    try:
        with Image.open(BytesIO(b"".join(core)), formats=("PNG",)) as image:
            return image.copy()
    except (OSError, SyntaxError) as exc:
        raise ValueError("Invalid PNG mask") from exc
