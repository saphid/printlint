"""Read-only SL1 and SL1S mask inspection. No resin process or fit verdict."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from . import _metadata
from ._archive import Member, directory, read_bytes
from ._mask import decode_mask, mask_size
from ._metadata import Declaration, Metadata, ResinSettings

__all__ = ["Declaration", "MaskPreview", "ResinJob", "ResinLayer", "ResinReport", "ResinSettings", "read_resin_job"]


@dataclass(frozen=True, slots=True)
class ResinLayer:
    """Raw grayscale observations with a half-open (left, top, right, bottom) box.

    Weighted coverage sums gray/255, while thresholded coverage counts pixels
    at or above 128. Physical areas use the corroborated display pixel pitch.
    """

    index: int
    size_px: tuple[int, int]
    pixels_sha256: str
    nonzero_box_px: tuple[int, int, int, int] | None
    gray_sum: int
    pixels_ge_128: int
    weighted_area_mm2: float | None
    area_ge_128_mm2: float | None


@dataclass(frozen=True, slots=True)
class ResinReport:
    """Layer indices are contiguous from zero. Source values retain their original keys.

    Only mutually consistent declarations in the reviewed format produce settings.
    Mask areas describe grayscale coverage and thresholded pixels, independent of
    the writer's estimates. Intended model chirality is unknown.
    """

    archive_sha256: str
    sources: dict[str, dict[str, str]]
    declarations: tuple[Declaration, ...]
    settings: ResinSettings | None
    missing: tuple[str, ...]
    conflicts: tuple[str, ...]
    unsupported: tuple[str, ...]
    layers: tuple[ResinLayer, ...]
    auxiliary: tuple[str, ...]

    @property
    def decoded_layer_count(self) -> int:
        return len(self.layers)

    @property
    def mask_size_px(self) -> tuple[int, int]:
        """Every decoded layer has the same width and height."""
        return self.layers[0].size_px


@dataclass(frozen=True, slots=True)
class MaskPreview:
    """Selected grayscale mask in display XY or, for review, in stored PNG order."""

    index: int
    axes: str
    pixel_size_mm: float | None
    image: Image.Image


@dataclass(frozen=True, slots=True)
class ResinJob:
    report: ResinReport
    preview: MaskPreview | None


def _layers(members: dict[str, Member], metadata: Metadata) -> tuple[list[Member], tuple[str, ...]]:
    pattern = re.compile(re.escape(metadata.prefix) + r"([0-9]{5})\.png")
    layers = {}
    auxiliary = []
    for name, member in members.items():
        if name in metadata.sources:
            continue
        if name == "mask.png" or re.fullmatch(r"thumbnail/thumbnail[1-9][0-9]{0,3}x[1-9][0-9]{0,3}\.png", name):
            member.read()  # Check ZIP integrity even for ignored payloads.
            auxiliary.append(name)
            continue
        match = pattern.fullmatch(name)
        if not match:
            raise ValueError("Unexpected member or ambiguous layer name")
        layers[int(match[1])] = member  # Exact names are unique in the checked directory.
    if not 0 < len(layers) <= _metadata.MAX_LAYERS:
        raise ValueError("Missing layers or layer count exceeds budget")
    if sorted(layers) != list(range(len(layers))):
        raise ValueError("Layer numbers must be contiguous from zero")
    return [layers[i] for i in range(len(layers))], tuple(sorted(auxiliary))


def _observe(index: int, image: Image.Image, settings: ResinSettings | None) -> ResinLayer:
    counts = image.histogram()
    gray_sum = sum(i * n for i, n in enumerate(counts))
    thresholded = sum(counts[128:])
    area = settings.pitch_mm**2 if settings else None
    return ResinLayer(
        index, image.size, hashlib.sha256(image.tobytes()).hexdigest(), image.getbbox(), gray_sum, thresholded,
        gray_sum / 255 * area if area is not None else None,
        thresholded * area if area is not None else None,
    )


def _preview(index: int, image: Image.Image, settings: ResinSettings | None) -> MaskPreview:
    if settings is None:
        return MaskPreview(index, "raw columns right, rows down", None, image)
    # SL1.cpp swaps the axes for portrait. For the checked mirror flags (1, 0),
    # RasterBase and AGGRaster map (column, row) to (height - 1 - row, column)
    # in bottom-left display coordinates. Show +Y up in a top-left image.
    return MaskPreview(index, "+X right, +Y up", settings.pitch_mm, image.transpose(Image.Transpose.TRANSVERSE))


def read_resin_job(source: str | Path | bytes, *, preview_layer: int | None = None) -> ResinJob:
    """Inspect a bounded archive and optionally retain one zero-based mask in memory.

    Malformed, ambiguous or over-budget inputs raise ValueError. Missing or
    inconsistent settings and unreviewed writers leave the preview in raw pixel
    coordinates and are identified in the report. The file name has no authority.
    """
    data = read_bytes(source)
    members = directory(data)
    metadata = Metadata(members)
    masks, auxiliary = _layers(members, metadata)
    if preview_layer is not None and (type(preview_layer) is not int or not 0 <= preview_layer < len(masks)):
        raise ValueError("Preview layer must be an existing zero-based index")
    first = masks[0].read()
    size = mask_size(first, len(masks))
    settings = metadata.resolve(len(masks), size)
    layers = []
    preview = None
    for index, mask in enumerate(masks):
        image = decode_mask(first if index == 0 else mask.read(), size)
        layers.append(_observe(index, image, settings))
        if index == preview_layer:
            preview = _preview(index, image, settings)
        del image
    report = ResinReport(
        hashlib.sha256(data).hexdigest(), metadata.sources, metadata.declarations, settings,
        tuple(sorted(metadata.missing)), tuple(sorted(metadata.conflicts)), tuple(sorted(metadata.unsupported)),
        tuple(layers), auxiliary,
    )
    return ResinJob(report, preview)
