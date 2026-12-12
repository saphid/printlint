"""Exercise the ZIP and PNG boundaries with tiny synthetic byte streams."""

from __future__ import annotations

import struct
import zipfile
import zlib
from io import BytesIO

import pytest

from printlint.resin import _archive, _mask, _metadata, read_resin_job


def chunk(tag, data=b""):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))


def header(width=2, height=2, depth=8, color=0, interlace=0):
    ihdr = struct.pack(">II5B", width, height, depth, color, 0, 0, interlace)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)


ROWS = b"\0\0\xff\0\x80\x7f"
DATA = zlib.compress(ROWS)
END = chunk(b"IEND")
PNG = header() + chunk(b"IDAT", DATA) + END
INI = b"jobDir = part\n"
LAYER = "part00000.png"


class Stream(BytesIO):
    def seek(self, *args):
        raise OSError("Write streaming ZIP descriptors")


def package(mask=PNG, *, extra=(), stream=False, method=zipfile.ZIP_DEFLATED):
    data = Stream() if stream else BytesIO()
    with zipfile.ZipFile(data, "w", method) as archive:
        archive.writestr("config.ini", INI)
        archive.writestr(LAYER, mask)
        for name, value in extra:
            archive.writestr(name, value)
    return data.getvalue()


def test_signed_descriptors_stored_members_and_ancillary_data():
    # Sub-filtered second row. Decompressing this ignored comment exceeds
    # Pillow's compressed-text limit, even though the image is only four pixels.
    comment = chunk(b"zTXt", b"note\0\0" + zlib.compress(b"X" * (1 << 20) + b"!"))
    filtered = zlib.compress(b"\0\0\xff\x01\x80\xff")
    png = header() + comment + chunk(b"IDAT", filtered[:3]) + chunk(b"IDAT", filtered[3:]) + END
    for data in (package(mask=png, stream=True), package(method=zipfile.ZIP_STORED)):
        job = read_resin_job(data, preview_layer=0)
        assert job.preview.image.tobytes() == b"\0\xff\x80\x7f"
        assert job.preview.image.info == {}
        assert job.report.settings is None


@pytest.mark.parametrize("bad", [
    b"not a png", PNG[:33], PNG[:-1], PNG + b"x", header() + END, PNG[:-12] + chunk(b"IEND", b"x"),
    header(0) + PNG[33:], header(2**31) + PNG[33:], header(depth=16) + PNG[33:],
    header(color=2) + PNG[33:], header(interlace=1) + PNG[33:],
    header() + chunk(b"tRNS", b"\0\0") + PNG[33:],
    header() + chunk(b"acTL", b"\0" * 8) + PNG[33:],
    header() + PNG[8:], PNG[:32] + bytes([PNG[32] ^ 1]) + PNG[33:],
    header() + chunk(b"IDAT", DATA[:1]) + chunk(b"tEXt", b"a\0b") + chunk(b"IDAT", DATA[1:]) + END,
    header() + chunk(b"tEXt", b"a\0b") * 64 + PNG[33:],
], ids=lambda data: f"png-{len(data)}")
def test_bad_png_framing(bad):
    with pytest.raises(ValueError):
        read_resin_job(package(bad))


@pytest.mark.parametrize("compressed", [
    DATA[:-1], DATA + b"x", DATA + DATA, b"bad", zlib.compress(ROWS[:-1]), zlib.compress(ROWS + b"x"),
    zlib.compress(b"\x05" + ROWS[1:]), zlib.compress(b"\0" * 100_000),
])
def test_require_exact_complete_scanlines(compressed):
    with pytest.raises(ValueError):
        read_resin_job(package(header() + chunk(b"IDAT", compressed) + END))


def test_check_every_layer_even_if_a_different_one_was_selected():
    with pytest.raises(ValueError, match="Inconsistent layer"):
        read_resin_job(package(extra=[("part00001.png", header(1) + PNG[33:])]), preview_layer=0)


def test_limit_actual_layers_without_relying_on_a_declaration():
    data = package(extra=[(f"part{i:05d}.png", PNG) for i in range(1, 501)])
    with pytest.raises(ValueError, match="layer count"):
        read_resin_job(data)


@pytest.mark.parametrize("name", ["config.ini", LAYER])
def test_exact_duplicate_metadata_or_layer(name):
    with pytest.warns(UserWarning, match="Duplicate"):
        data = package(extra=[(name, INI if name.endswith(".ini") else PNG)])
    with pytest.raises(ValueError, match="Duplicate ZIP"):
        read_resin_job(data)


@pytest.mark.parametrize("name", ["CONFIG.INI", LAYER.upper(), "../mask.png", "thumbnail/../x", "/a.png", r"x\z.png"])
def test_names_are_exact_unique_and_safe(name):
    with pytest.raises(ValueError, match="Duplicate ZIP|Unsafe ZIP"):
        read_resin_job(package(extra=[(name, b"x")]))


@pytest.mark.parametrize(("module", "limit", "value"), [
    (_archive, "MAX_ARCHIVE_BYTES", 80), (_archive, "MAX_DIRECTORY_BYTES", 50), (_archive, "MAX_MEMBERS", 1),
    (_archive, "MAX_MEMBER_BYTES", len(PNG) - 1), (_archive, "MAX_METADATA_BYTES", len(INI) - 1),
    (_archive, "MAX_EXPANDED_BYTES", len(PNG) * 2), (_metadata, "MAX_LAYERS", 1),
    (_mask, "MAX_PIXELS", 3), (_mask, "MAX_TOTAL_PIXELS", 7),
])
def test_budgets_apply_before_preview(tmp_path, monkeypatch, module, limit, value):
    path = tmp_path / "input.sl1s"
    path.write_bytes(package(extra=[("part00001.png", PNG)]))
    monkeypatch.setattr(module, limit, value)
    with pytest.raises(ValueError):
        read_resin_job(path, preview_layer=0)


@pytest.mark.parametrize(("record", "offset", "fmt", "value"), [
    ("end", 4, "H", 1), ("end", 8, "HH", (1, 1)), ("end", 12, "I", 0xFFFFFFFF),
    ("end", 16, "I", 10), ("central", 6, "H", 45), ("central", 8, "H", 1),
    ("central", 10, "H", 12), ("central", 28, "H", 0xFFFF), ("central", 30, "H", 0xFFFF),
    ("central", 34, "H", 1), ("central", 38, "I", 0o120777 << 16), ("central", 42, "I", 0xFFFFFFFF),
    ("local", 6, "H", 8), ("local", 8, "H", 0), ("local", 14, "I", 0),
    ("local", 22, "I", 1), ("local", 30, "B", ord("A")), ("local", 31, "B", 0),
])
def test_invalid_zip_directory_and_local_records(record, offset, fmt, value):
    data = bytearray(package())
    pos = {"local": 0, "central": data.index(b"PK\x01\x02"), "end": len(data) - 22}[record]
    struct.pack_into("<" + fmt, data, pos + offset, *(value if isinstance(value, tuple) else (value,)))
    with pytest.raises(ValueError):
        read_resin_job(bytes(data))


def test_invalid_descriptor_and_archive_truncation():
    data = package(stream=True)
    for bad in (b"", b"bad" * 100, data[:-1], data + b"x", data.replace(b"PK\x07\x08", b"fake", 1)):
        with pytest.raises(ValueError):
            read_resin_job(bad)


def test_matching_directory_and_local_sizes_cannot_truncate_a_deflate_stream():
    # A decoder that accepts the claimed length and CRC could miss the extra byte.
    data = bytearray(package())
    prefix = INI.rstrip()
    central = data.index(b"PK\x01\x02")
    for pos in (14, central + 16):
        struct.pack_into("<I", data, pos, zlib.crc32(prefix))
        struct.pack_into("<I", data, pos + 8, len(prefix))
    with pytest.raises(ValueError, match="expanded length"):
        read_resin_job(bytes(data))


def test_invalid_version_even_if_local_and_central_records_agree():
    data = bytearray(package())
    struct.pack_into("<H", data, 4, 0)
    struct.pack_into("<H", data, data.index(b"PK\x01\x02") + 6, 0)
    with pytest.raises(ValueError):
        read_resin_job(bytes(data))


def test_overlapping_members_even_when_local_lengths_agree():
    data = bytearray(package())
    for offset in (18, data.index(b"PK\x01\x02") + 20):
        packed = struct.unpack_from("<I", data, offset)[0]
        struct.pack_into("<I", data, offset, packed + 1)
    with pytest.raises(ValueError, match="Overlapping"):
        read_resin_job(bytes(data))


def test_empty_mask_is_observable():
    mask = header() + chunk(b"IDAT", zlib.compress(b"\0" * 6)) + END
    layer, = read_resin_job(package(mask)).report.layers
    assert (layer.nonzero_box_px, layer.gray_sum, layer.pixels_ge_128) == (None, 0, 0)


def test_crc_checked_even_for_ignored_mask():
    data = bytearray(package(extra=[("mask.png", b"unused")], method=zipfile.ZIP_STORED))
    data[data.index(b"unused")] ^= 1
    with pytest.raises(ValueError, match="CRC"):
        read_resin_job(bytes(data))
