#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Pure-Python Adobe DNG 1.4 ``LinearRaw`` writer.

The module writes an uncompressed, 16-bit, interleaved (chunky) RGB DNG that
follows the Adobe Digital Negative Specification 1.4.0.0.  It contains a
small self-contained TIFF/IFD writer, so no Adobe DNG SDK or third-party
TIFF/DNG library is required.  Pillow is used only to build the optional
8-bit JPEG preview in a SubIFD; the main image is always written even if the
preview cannot be produced.

Main entry point::

    from avata360.dngwriter import write_linear_dng

    info = write_linear_dng("out.dng", rgb16, metadata)

``rgb16`` must be a numpy ``uint16`` array with shape ``(height, width, 3)``
holding linear RGB values in the 0..65535 range (row 0 is the top row).

The writer emits a little-endian TIFF with the raw image in IFD0:

    header (8 bytes)
    IFD0 table + external tag values
    optional preview SubIFD table + external tag values
    optional JPEG preview bytes
    main image strip (height * width * 3 * 2 bytes, interleaved RGB16)

All offsets are computed explicitly; no placeholder is left unresolved.
"""

from __future__ import annotations

import datetime as _dt
import io
import logging
import os
import struct
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

logger = logging.getLogger(__name__)

__all__ = [
    "DNGWriteResult",
    "DNG_VERSION",
    "DNG_BACKWARD_VERSION",
    "PHOTOMETRIC_LINEAR_RAW",
    "write_linear_dng",
    "write_bayer_dng",
    "write_dng",
]

# ---------------------------------------------------------------------------
# TIFF field types (TIFF 6.0 section 2)
# ---------------------------------------------------------------------------
TIFF_BYTE = 1
TIFF_ASCII = 2
TIFF_SHORT = 3
TIFF_LONG = 4
TIFF_RATIONAL = 5
TIFF_SBYTE = 6
TIFF_UNDEFINED = 7
TIFF_SSHORT = 8
TIFF_SLONG = 9
TIFF_SRATIONAL = 10
TIFF_FLOAT = 11
TIFF_DOUBLE = 12
TIFF_IFD = 13

TYPE_SIZES = {
    TIFF_BYTE: 1,
    TIFF_ASCII: 1,
    TIFF_SHORT: 2,
    TIFF_LONG: 4,
    TIFF_RATIONAL: 8,
    TIFF_SBYTE: 1,
    TIFF_UNDEFINED: 1,
    TIFF_SSHORT: 2,
    TIFF_SLONG: 4,
    TIFF_SRATIONAL: 8,
    TIFF_FLOAT: 4,
    TIFF_DOUBLE: 8,
    TIFF_IFD: 4,
}

# ---------------------------------------------------------------------------
# TIFF tag ids used here
# ---------------------------------------------------------------------------
TAG_NEW_SUBFILE_TYPE = 254
TAG_IMAGE_WIDTH = 256
TAG_IMAGE_LENGTH = 257
TAG_BITS_PER_SAMPLE = 258
TAG_COMPRESSION = 259
TAG_PHOTOMETRIC_INTERPRETATION = 262
TAG_IMAGE_DESCRIPTION = 270
TAG_MAKE = 271
TAG_MODEL = 272
TAG_STRIP_OFFSETS = 273
TAG_ORIENTATION = 274
TAG_SAMPLES_PER_PIXEL = 277
TAG_ROWS_PER_STRIP = 278
TAG_STRIP_BYTE_COUNTS = 279
TAG_PLANAR_CONFIGURATION = 284
TAG_SOFTWARE = 305
TAG_DATETIME = 306
TAG_SUB_IFDS = 330
TAG_XMP = 700
TAG_YCBCR_COEFFICIENTS = 529
TAG_YCBCR_SUBSAMPLING = 530
TAG_YCBCR_POSITIONING = 531
TAG_REFERENCE_BLACK_WHITE = 532
TAG_CFA_REPEAT_PATTERN_DIM = 33421
TAG_CFA_PATTERN = 33422
TAG_CFA_PLANE_COLOR = 50710
TAG_CFA_LAYOUT = 50711

TAG_DNG_VERSION = 50706
TAG_DNG_BACKWARD_VERSION = 50707
TAG_UNIQUE_CAMERA_MODEL = 50708
TAG_BLACK_LEVEL_REPEAT_DIM = 50713
TAG_BLACK_LEVEL = 50714
TAG_WHITE_LEVEL = 50717
TAG_DEFAULT_SCALE = 50718
TAG_DEFAULT_CROP_ORIGIN = 50719
TAG_DEFAULT_CROP_SIZE = 50720
TAG_COLOR_MATRIX_1 = 50721
TAG_COLOR_MATRIX_2 = 50722
TAG_ANALOG_BALANCE = 50727
TAG_AS_SHOT_NEUTRAL = 50728
TAG_BASELINE_EXPOSURE = 50730
TAG_BASELINE_NOISE = 50731
TAG_BASELINE_SHARPNESS = 50732
TAG_LINEAR_RESPONSE_LIMIT = 50734
TAG_CALIBRATION_ILLUMINANT_1 = 50778
TAG_CALIBRATION_ILLUMINANT_2 = 50779
TAG_BEST_QUALITY_SCALE = 50780
TAG_ORIGINAL_RAW_FILE_NAME = 50827
TAG_ACTIVE_AREA = 50829
TAG_COLORIMETRIC_REFERENCE = 50879
TAG_CAMERA_SERIAL_NUMBER = 50735
TAG_PROFILE_NAME = 50936
TAG_PROFILE_TONE_CURVE = 50940
TAG_PROFILE_EMBED_POLICY = 50941

# Values from the DNG 1.4 specification (also used by Adobe DNG SDK)
PHOTOMETRIC_LINEAR_RAW = 34892
COMPRESSION_NONE = 1
COMPRESSION_JPEG = 7
PHOTOMETRIC_YCBCR = 6
DNG_VERSION = (1, 4, 0, 0)
DNG_BACKWARD_VERSION = (1, 1, 0, 0)
CALIBRATION_ILLUMINANT_STANDARD_LIGHT_A = 17
CALIBRATION_ILLUMINANT_D65 = 21


# ---------------------------------------------------------------------------
# Tag encoding helpers
# ---------------------------------------------------------------------------
class _Tag:
    """One TIFF IFD entry before serialization."""

    __slots__ = ("tag", "typ", "values")

    def __init__(self, tag: int, typ: int, values: Any) -> None:
        self.tag = int(tag)
        self.typ = int(typ)
        self.values = values

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"_Tag({self.tag}, {self.typ}, {self.values!r})"


def _as_sequence(values: Any) -> tuple[Any, ...]:
    if isinstance(values, np.ndarray):
        return tuple(values.ravel().tolist())
    if isinstance(values, (list, tuple)):
        return tuple(values)
    return (values,)


def _rational_pair(value: Any, *, signed: bool) -> tuple[int, int]:
    """Convert a number to a TIFF RATIONAL/SRATIONAL numerator/denominator."""
    if isinstance(value, (tuple, list)):
        if len(value) != 2:
            raise ValueError(f"rational pair must have 2 items, got {value!r}")
        num, den = int(value[0]), int(value[1])
    else:
        if isinstance(value, (Fraction, int, np.integer)):
            frac = Fraction(int(value), 1) if isinstance(value, (int, np.integer)) else Fraction(value)
        else:
            frac = Fraction(float(value)).limit_denominator(1_000_000)
        num, den = frac.numerator, frac.denominator
    if den == 0:
        raise ValueError(f"rational denominator must not be zero: {value!r}")
    if signed:
        if num < -(2**31) or num >= 2**31 or den >= 2**32:
            raise OverflowError(f"SRATIONAL out of range: {value!r}")
    else:
        if num < 0:
            raise ValueError(f"RATIONAL must be non-negative: {value!r}")
        if num >= 2**32 or den >= 2**32:
            raise OverflowError(f"RATIONAL out of range: {value!r}")
    return num, den


def _encode_value(typ: int, values: Any) -> tuple[bytes, int]:
    """Return ``(payload_bytes, element_count)`` for a TIFF value."""
    if typ == TIFF_ASCII:
        if isinstance(values, bytes):
            raw = values
        else:
            raw = str(values).encode("utf-8")
        if not raw.endswith(b"\x00"):
            raw += b"\x00"
        return raw, len(raw)

    if typ in (TIFF_BYTE, TIFF_UNDEFINED, TIFF_SBYTE):
        if isinstance(values, (bytes, bytearray, memoryview)):
            raw = bytes(values)
        else:
            seq = _as_sequence(values)
            fmt = "b" if typ == TIFF_SBYTE else "B"
            raw = struct.pack("<%d%s" % (len(seq), fmt), *[int(v) for v in seq])
        return raw, len(raw)

    seq = _as_sequence(values)

    if typ == TIFF_SHORT:
        return struct.pack("<%dH" % len(seq), *[int(v) & 0xFFFF for v in seq]), len(seq)
    if typ == TIFF_SSHORT:
        return struct.pack("<%dh" % len(seq), *[int(v) for v in seq]), len(seq)
    if typ == TIFF_LONG or typ == TIFF_IFD:
        return struct.pack("<%dI" % len(seq), *[int(v) & 0xFFFFFFFF for v in seq]), len(seq)
    if typ == TIFF_SLONG:
        return struct.pack("<%di" % len(seq), *[int(v) for v in seq]), len(seq)
    if typ == TIFF_RATIONAL:
        pairs = [_rational_pair(v, signed=False) for v in seq]
        raw = b"".join(struct.pack("<II", num, den) for num, den in pairs)
        return raw, len(pairs)
    if typ == TIFF_SRATIONAL:
        pairs = [_rational_pair(v, signed=True) for v in seq]
        raw = b"".join(struct.pack("<ii", num, den) for num, den in pairs)
        return raw, len(pairs)
    if typ == TIFF_FLOAT:
        return struct.pack("<%df" % len(seq), *[float(v) for v in seq]), len(seq)
    if typ == TIFF_DOUBLE:
        return struct.pack("<%dd" % len(seq), *[float(v) for v in seq]), len(seq)

    raise ValueError(f"unsupported TIFF field type: {typ}")


def _align(value: int, alignment: int = 2) -> int:
    remainder = value % alignment
    return value if remainder == 0 else value + alignment - remainder


def _ifd_size(tags: Sequence[_Tag]) -> int:
    """Size in bytes of an IFD including its external value area."""
    size = 2 + 12 * len(tags) + 4
    for item in tags:
        payload, _ = _encode_value(item.typ, item.values)
        if len(payload) > 4:
            size += _align(len(payload), 2)
    return size


def _build_ifd(tags: Sequence[_Tag], offset: int) -> bytes:
    """Serialize one IFD (sorted by tag id) at absolute file ``offset``."""
    ordered = sorted(tags, key=lambda item: item.tag)
    for previous, current in zip(ordered, ordered[1:]):
        if previous.tag == current.tag:
            raise ValueError(f"duplicate TIFF tag {current.tag}")

    table_size = 2 + 12 * len(ordered) + 4
    external = bytearray()
    records: list[bytes] = []

    for item in ordered:
        payload, count = _encode_value(item.typ, item.values)
        if len(payload) <= 4:
            value_field = payload + b"\x00" * (4 - len(payload))
        else:
            value_offset = offset + table_size + len(external)
            value_field = struct.pack("<I", value_offset)
            external += payload
            if len(payload) & 1:
                external += b"\x00"
        records.append(struct.pack("<HHI", item.tag, item.typ, count) + value_field)

    return (
        struct.pack("<H", len(ordered))
        + b"".join(records)
        + struct.pack("<I", 0)  # next IFD offset
        + bytes(external)
    )


# ---------------------------------------------------------------------------
# Metadata helpers
# ---------------------------------------------------------------------------
def _matrix3x3(value: Any, name: str) -> tuple[Any, ...]:
    if value is None:
        return (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    if isinstance(value, np.ndarray):
        flat = tuple(float(v) for v in value.ravel().tolist())
    elif isinstance(value, (list, tuple)):
        if len(value) == 3 and all(isinstance(row, (list, tuple, np.ndarray)) for row in value):
            flat = tuple(float(v) for row in value for v in row)
        else:
            flat = tuple(float(v) for v in value)
    else:
        raise ValueError(f"{name} must be a 3x3 matrix or a flat sequence of 9 numbers")
    if len(flat) != 9:
        raise ValueError(f"{name} must contain exactly 9 values, got {len(flat)}")
    return flat


def _triple(value: Any, name: str) -> tuple[Any, ...]:
    if value is None:
        return (1.0, 1.0, 1.0)
    if isinstance(value, np.ndarray):
        seq = tuple(value.ravel().tolist())
    elif isinstance(value, (list, tuple)):
        seq = tuple(value)
    else:
        raise ValueError(f"{name} must be a sequence of three numbers")
    if len(seq) != 3:
        raise ValueError(f"{name} must contain exactly 3 values, got {len(seq)}")
    return seq


def _format_datetime(value: Any) -> str:
    if value is None:
        return _dt.datetime.now().strftime("%Y:%m:%d %H:%M:%S")
    if isinstance(value, _dt.datetime):
        return value.strftime("%Y:%m:%d %H:%M:%S")
    if isinstance(value, _dt.date):
        return value.strftime("%Y:%m:%d 00:00:00")
    text = str(value).strip()
    # Accept ISO-8601 like "2024-01-02T03:04:05" or "2024-01-02 03:04:05".
    if len(text) >= 19 and text[4] in "-/" and text[7] in "-/":
        text = text[:4] + ":" + text[5:7] + ":" + text[8:]
        text = text.replace("T", " ", 1)
    return text


def _normalise_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    md: dict[str, Any] = dict(metadata or {})

    make = str(md.get("make", "DJI"))
    model = str(md.get("model", "Avata 360"))
    unique = md.get("unique_camera_model")
    if unique is None or str(unique).strip() == "":
        unique = f"{make} {model}".strip()

    md["make"] = make
    md["model"] = model
    md["unique_camera_model"] = str(unique)
    md["color_matrix1"] = _matrix3x3(md.get("color_matrix1"), "color_matrix1")
    md["color_matrix2"] = _matrix3x3(md.get("color_matrix2"), "color_matrix2")
    md["as_shot_neutral"] = _triple(md.get("as_shot_neutral"), "as_shot_neutral")
    md["calibration_illuminant1"] = int(
        md.get("calibration_illuminant1", CALIBRATION_ILLUMINANT_STANDARD_LIGHT_A)
    )
    md["calibration_illuminant2"] = int(
        md.get("calibration_illuminant2", CALIBRATION_ILLUMINANT_D65)
    )
    md["baseline_exposure"] = md.get("baseline_exposure", 0.0)

    software = md.get("software")
    if software is None or str(software).strip() == "":
        software = "avata360-studio dngwriter"
    md["software"] = str(software)
    md["datetime"] = _format_datetime(md.get("datetime"))

    orientation = int(md.get("orientation", 1))
    if not 1 <= orientation <= 8:
        raise ValueError(f"orientation must be in 1..8, got {orientation}")
    md["orientation"] = orientation

    source = md.get("source_filename")
    md["source_filename"] = None if source is None else str(source)

    return md


# ---------------------------------------------------------------------------
# Optional JPEG preview
# ---------------------------------------------------------------------------
def _srgb_lut() -> np.ndarray:
    """LUT mapping 8-bit linear values to 8-bit sRGB-encoded values."""
    values = np.empty(256, dtype=np.uint8)
    for i in range(256):
        linear = i / 255.0
        if linear <= 0.0031308:
            encoded = 12.92 * linear
        else:
            encoded = 1.055 * (linear ** (1.0 / 2.4)) - 0.055
        values[i] = int(round(max(0.0, min(1.0, encoded)) * 255.0))
    return values


def _make_preview_jpeg(
    rgb16: np.ndarray,
    *,
    max_size: int = 1024,
    quality: int = 90,
) -> bytes | None:
    """Build an 8-bit sRGB JPEG preview.  Returns ``None`` on any failure."""
    try:
        from PIL import Image  # imported lazily: preview is optional
    except Exception as exc:  # pragma: no cover - Pillow normally present
        logger.warning("DNG preview disabled: Pillow unavailable (%s)", exc)
        return None

    try:
        height, width = rgb16.shape[:2]
        max_size = max(16, int(max_size))

        # Sub-sample first (nearest) to bound memory use for very large frames.
        longest = max(height, width)
        step = max(1, int(np.ceil(longest / (max_size * 2.0))))
        small = rgb16[::step, ::step]

        # 16-bit linear -> 8-bit linear -> sRGB transfer curve.
        linear8 = (small >> 8).astype(np.uint8, copy=False)
        arr = _srgb_lut()[linear8]
        image = Image.fromarray(arr, mode="RGB")
        if max(image.size) > max_size:
            image.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

        buffer = io.BytesIO()
        image.save(
            buffer,
            format="JPEG",
            quality=int(quality),
            subsampling=0,  # 4:4:4, matches YCbCrSubSampling=(1,1) below
            optimize=True,
        )
        data = buffer.getvalue()
        if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
            raise ValueError("Pillow returned an invalid JPEG stream")
        return data
    except Exception as exc:
        logger.warning("DNG preview generation failed (%s); writing raw image only", exc)
        return None


# ---------------------------------------------------------------------------
# Main writer
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class DNGWriteResult:
    """Summary of a written DNG file."""

    path: str
    width: int
    height: int
    file_size: int
    image_offset: int
    image_bytes: int
    preview_bytes: int
    tag_list: tuple[int, ...]


def _build_raw_ifd_tags(
    *,
    width: int,
    height: int,
    strip_offset: int,
    strip_byte_count: int,
    sub_ifd_offset: int | None,
    md: Mapping[str, Any],
) -> list[_Tag]:
    tags: list[_Tag] = [
        _Tag(TAG_NEW_SUBFILE_TYPE, TIFF_LONG, (0,)),
        _Tag(TAG_IMAGE_WIDTH, TIFF_LONG, (width,)),
        _Tag(TAG_IMAGE_LENGTH, TIFF_LONG, (height,)),
        _Tag(TAG_BITS_PER_SAMPLE, TIFF_SHORT, (16, 16, 16)),
        _Tag(TAG_COMPRESSION, TIFF_SHORT, (COMPRESSION_NONE,)),
        _Tag(TAG_PHOTOMETRIC_INTERPRETATION, TIFF_SHORT, (PHOTOMETRIC_LINEAR_RAW,)),
        _Tag(TAG_IMAGE_DESCRIPTION, TIFF_ASCII, f"{md['make']} {md['model']} LinearRaw"),
        _Tag(TAG_MAKE, TIFF_ASCII, md["make"]),
        _Tag(TAG_MODEL, TIFF_ASCII, md["model"]),
        _Tag(TAG_STRIP_OFFSETS, TIFF_LONG, (strip_offset,)),
        _Tag(TAG_ORIENTATION, TIFF_SHORT, (md["orientation"],)),
        _Tag(TAG_SAMPLES_PER_PIXEL, TIFF_SHORT, (3,)),
        _Tag(TAG_ROWS_PER_STRIP, TIFF_LONG, (height,)),
        _Tag(TAG_STRIP_BYTE_COUNTS, TIFF_LONG, (strip_byte_count,)),
        _Tag(TAG_PLANAR_CONFIGURATION, TIFF_SHORT, (1,)),
        _Tag(TAG_SOFTWARE, TIFF_ASCII, md["software"]),
        _Tag(TAG_DATETIME, TIFF_ASCII, md["datetime"]),
        _Tag(TAG_DNG_VERSION, TIFF_BYTE, bytes(DNG_VERSION)),
        _Tag(TAG_DNG_BACKWARD_VERSION, TIFF_BYTE, bytes(DNG_BACKWARD_VERSION)),
        _Tag(TAG_UNIQUE_CAMERA_MODEL, TIFF_ASCII, md["unique_camera_model"]),
        _Tag(TAG_BLACK_LEVEL_REPEAT_DIM, TIFF_SHORT, (1, 1)),
        _Tag(TAG_BLACK_LEVEL, TIFF_RATIONAL, (0.0, 0.0, 0.0)),
        _Tag(TAG_WHITE_LEVEL, TIFF_SHORT, (65535, 65535, 65535)),
        _Tag(TAG_DEFAULT_SCALE, TIFF_RATIONAL, (1.0, 1.0)),
        _Tag(TAG_DEFAULT_CROP_ORIGIN, TIFF_RATIONAL, (0.0, 0.0)),
        _Tag(TAG_DEFAULT_CROP_SIZE, TIFF_RATIONAL, (float(width), float(height))),
        _Tag(TAG_COLOR_MATRIX_1, TIFF_SRATIONAL, md["color_matrix1"]),
        _Tag(TAG_COLOR_MATRIX_2, TIFF_SRATIONAL, md["color_matrix2"]),
        _Tag(TAG_ANALOG_BALANCE, TIFF_RATIONAL, (1.0, 1.0, 1.0)),
        _Tag(TAG_AS_SHOT_NEUTRAL, TIFF_RATIONAL, md["as_shot_neutral"]),
        _Tag(TAG_BASELINE_EXPOSURE, TIFF_SRATIONAL, md["baseline_exposure"]),
        _Tag(TAG_BASELINE_NOISE, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_BASELINE_SHARPNESS, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_LINEAR_RESPONSE_LIMIT, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_CALIBRATION_ILLUMINANT_1, TIFF_SHORT, (md["calibration_illuminant1"],)),
        _Tag(TAG_CALIBRATION_ILLUMINANT_2, TIFF_SHORT, (md["calibration_illuminant2"],)),
        _Tag(TAG_BEST_QUALITY_SCALE, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_ACTIVE_AREA, TIFF_LONG, (0, 0, height, width)),
        _Tag(TAG_COLORIMETRIC_REFERENCE, TIFF_SHORT, (0,)),
        _Tag(TAG_PROFILE_NAME, TIFF_ASCII, "Embedded"),
        _Tag(TAG_PROFILE_EMBED_POLICY, TIFF_LONG, (0,)),
    ]
    if md["source_filename"]:
        tags.append(_Tag(TAG_ORIGINAL_RAW_FILE_NAME, TIFF_ASCII, md["source_filename"]))
    if md.get("camera_serial"):
        tags.append(_Tag(TAG_CAMERA_SERIAL_NUMBER, TIFF_ASCII, str(md["camera_serial"])))
    tone_curve = md.get("profile_tone_curve")
    if tone_curve:
        vals = tuple(float(v) for v in tone_curve)
        if len(vals) >= 2:
            tags.append(_Tag(TAG_PROFILE_TONE_CURVE, TIFF_FLOAT, vals))
    xmp = md.get("xmp")
    if isinstance(xmp, str) and xmp.lstrip().startswith("<"):
        tags.append(_Tag(TAG_XMP, TIFF_BYTE, xmp.encode("utf-8")))
    elif isinstance(xmp, (bytes, bytearray)) and bytes(xmp).lstrip().startswith(b"<"):
        tags.append(_Tag(TAG_XMP, TIFF_BYTE, bytes(xmp)))
    if sub_ifd_offset is not None:
        tags.append(_Tag(TAG_SUB_IFDS, TIFF_LONG, (sub_ifd_offset,)))
    return tags


def _build_bayer_ifd_tags(
    *,
    width: int,
    height: int,
    strip_offset: int,
    strip_byte_count: int,
    sub_ifd_offset: int | None,
    md: Mapping[str, Any],
) -> list[_Tag]:
    """IFD0 tags for a single-channel CFA (Bayer) DNG."""
    cfa = tuple(int(v) for v in md.get("cfa_pattern", (0, 1, 1, 2)))
    if len(cfa) != 4:
        raise ValueError("cfa_pattern must contain 4 values")
    tags: list[_Tag] = [
        _Tag(TAG_NEW_SUBFILE_TYPE, TIFF_LONG, (0,)),
        _Tag(TAG_IMAGE_WIDTH, TIFF_LONG, (width,)),
        _Tag(TAG_IMAGE_LENGTH, TIFF_LONG, (height,)),
        _Tag(TAG_BITS_PER_SAMPLE, TIFF_SHORT, (16,)),
        _Tag(TAG_COMPRESSION, TIFF_SHORT, (COMPRESSION_NONE,)),
        _Tag(TAG_PHOTOMETRIC_INTERPRETATION, TIFF_SHORT, (32803,)),
        _Tag(TAG_IMAGE_DESCRIPTION, TIFF_ASCII, f"{md['make']} {md['model']} CFA"),
        _Tag(TAG_MAKE, TIFF_ASCII, md["make"]),
        _Tag(TAG_MODEL, TIFF_ASCII, md["model"]),
        _Tag(TAG_STRIP_OFFSETS, TIFF_LONG, (strip_offset,)),
        _Tag(TAG_ORIENTATION, TIFF_SHORT, (md["orientation"],)),
        _Tag(TAG_SAMPLES_PER_PIXEL, TIFF_SHORT, (1,)),
        _Tag(TAG_ROWS_PER_STRIP, TIFF_LONG, (height,)),
        _Tag(TAG_STRIP_BYTE_COUNTS, TIFF_LONG, (strip_byte_count,)),
        _Tag(TAG_PLANAR_CONFIGURATION, TIFF_SHORT, (1,)),
        _Tag(TAG_SOFTWARE, TIFF_ASCII, md["software"]),
        _Tag(TAG_DATETIME, TIFF_ASCII, md["datetime"]),
        _Tag(TAG_DNG_VERSION, TIFF_BYTE, bytes(DNG_VERSION)),
        _Tag(TAG_DNG_BACKWARD_VERSION, TIFF_BYTE, bytes(DNG_BACKWARD_VERSION)),
        _Tag(TAG_UNIQUE_CAMERA_MODEL, TIFF_ASCII, md["unique_camera_model"]),
        _Tag(TAG_CFA_REPEAT_PATTERN_DIM, TIFF_SHORT, (2, 2)),
        _Tag(TAG_CFA_PATTERN, TIFF_BYTE, bytes(cfa)),
        _Tag(TAG_CFA_PLANE_COLOR, TIFF_BYTE, (0, 1, 2)),
        _Tag(TAG_CFA_LAYOUT, TIFF_SHORT, (1,)),
        _Tag(TAG_BLACK_LEVEL_REPEAT_DIM, TIFF_SHORT, (1, 1)),
        _Tag(TAG_BLACK_LEVEL, TIFF_RATIONAL, (0.0,)),
        _Tag(TAG_WHITE_LEVEL, TIFF_SHORT, (65535,)),
        _Tag(TAG_DEFAULT_SCALE, TIFF_RATIONAL, (1.0, 1.0)),
        _Tag(TAG_DEFAULT_CROP_ORIGIN, TIFF_RATIONAL, (0.0, 0.0)),
        _Tag(TAG_DEFAULT_CROP_SIZE, TIFF_RATIONAL, (float(width), float(height))),
        _Tag(TAG_COLOR_MATRIX_1, TIFF_SRATIONAL, md["color_matrix1"]),
        _Tag(TAG_COLOR_MATRIX_2, TIFF_SRATIONAL, md["color_matrix2"]),
        _Tag(TAG_ANALOG_BALANCE, TIFF_RATIONAL, (1.0, 1.0, 1.0)),
        _Tag(TAG_AS_SHOT_NEUTRAL, TIFF_RATIONAL, md["as_shot_neutral"]),
        _Tag(TAG_BASELINE_EXPOSURE, TIFF_SRATIONAL, md["baseline_exposure"]),
        _Tag(TAG_BASELINE_NOISE, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_BASELINE_SHARPNESS, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_LINEAR_RESPONSE_LIMIT, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_CALIBRATION_ILLUMINANT_1, TIFF_SHORT, (md["calibration_illuminant1"],)),
        _Tag(TAG_CALIBRATION_ILLUMINANT_2, TIFF_SHORT, (md["calibration_illuminant2"],)),
        _Tag(TAG_BEST_QUALITY_SCALE, TIFF_RATIONAL, (1.0,)),
        _Tag(TAG_ACTIVE_AREA, TIFF_LONG, (0, 0, height, width)),
        _Tag(TAG_COLORIMETRIC_REFERENCE, TIFF_SHORT, (0,)),
        _Tag(TAG_PROFILE_NAME, TIFF_ASCII, "Embedded"),
        _Tag(TAG_PROFILE_EMBED_POLICY, TIFF_LONG, (0,)),
    ]
    if md["source_filename"]:
        tags.append(_Tag(TAG_ORIGINAL_RAW_FILE_NAME, TIFF_ASCII, md["source_filename"]))
    if md.get("camera_serial"):
        tags.append(_Tag(TAG_CAMERA_SERIAL_NUMBER, TIFF_ASCII, str(md["camera_serial"])))
    tone_curve = md.get("profile_tone_curve")
    if tone_curve:
        vals = tuple(float(v) for v in tone_curve)
        if len(vals) >= 2:
            tags.append(_Tag(TAG_PROFILE_TONE_CURVE, TIFF_FLOAT, vals))
    xmp = md.get("xmp")
    if isinstance(xmp, str) and xmp.lstrip().startswith("<"):
        tags.append(_Tag(TAG_XMP, TIFF_BYTE, xmp.encode("utf-8")))
    elif isinstance(xmp, (bytes, bytearray)) and bytes(xmp).lstrip().startswith(b"<"):
        tags.append(_Tag(TAG_XMP, TIFF_BYTE, bytes(xmp)))
    if sub_ifd_offset is not None:
        tags.append(_Tag(TAG_SUB_IFDS, TIFF_LONG, (sub_ifd_offset,)))
    return tags


def _build_preview_ifd_tags(
    *,
    width: int,
    height: int,
    jpeg_offset: int,
    jpeg_length: int,
    orientation: int,
) -> list[_Tag]:
    return [
        _Tag(TAG_NEW_SUBFILE_TYPE, TIFF_LONG, (1,)),  # reduced-resolution image
        _Tag(TAG_IMAGE_WIDTH, TIFF_LONG, (width,)),
        _Tag(TAG_IMAGE_LENGTH, TIFF_LONG, (height,)),
        _Tag(TAG_BITS_PER_SAMPLE, TIFF_SHORT, (8, 8, 8)),
        _Tag(TAG_COMPRESSION, TIFF_SHORT, (COMPRESSION_JPEG,)),
        _Tag(TAG_PHOTOMETRIC_INTERPRETATION, TIFF_SHORT, (PHOTOMETRIC_YCBCR,)),
        _Tag(TAG_STRIP_OFFSETS, TIFF_LONG, (jpeg_offset,)),
        _Tag(TAG_ORIENTATION, TIFF_SHORT, (orientation,)),
        _Tag(TAG_SAMPLES_PER_PIXEL, TIFF_SHORT, (3,)),
        _Tag(TAG_ROWS_PER_STRIP, TIFF_LONG, (height,)),
        _Tag(TAG_STRIP_BYTE_COUNTS, TIFF_LONG, (jpeg_length,)),
        _Tag(TAG_PLANAR_CONFIGURATION, TIFF_SHORT, (1,)),
        _Tag(TAG_YCBCR_COEFFICIENTS, TIFF_RATIONAL, (0.299, 0.587, 0.114)),
        _Tag(TAG_YCBCR_SUBSAMPLING, TIFF_SHORT, (1, 1)),
        _Tag(TAG_YCBCR_POSITIONING, TIFF_SHORT, (2,)),
        _Tag(TAG_REFERENCE_BLACK_WHITE, TIFF_RATIONAL, (0.0, 255.0, 128.0, 255.0, 128.0, 255.0)),
    ]


def _jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Read width/height from the SOF marker of a JPEG stream."""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("not a JPEG stream")
    pos = 2
    length = len(data)
    while pos + 4 <= length:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        pos += 2
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > length:
            break
        segment_length = struct.unpack(">H", data[pos:pos + 2])[0]
        if marker in (
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        ):
            if pos + 7 > length:
                break
            height = struct.unpack(">H", data[pos + 3:pos + 5])[0]
            width = struct.unpack(">H", data[pos + 5:pos + 7])[0]
            return int(width), int(height)
        pos += segment_length
    raise ValueError("JPEG SOF marker not found")


def write_linear_dng(
    path: str | os.PathLike[str],
    rgb16: np.ndarray,
    metadata: Mapping[str, Any] | None = None,
    *,
    preview: bool | None = None,
    preview_jpeg: bytes | bytearray | None = None,
) -> DNGWriteResult:
    """Write a DNG 1.4 ``LinearRaw`` file.

    Parameters
    ----------
    path:
        Destination file name.
    rgb16:
        ``numpy.ndarray`` with shape ``(height, width, 3)`` and dtype
        ``uint16``.  Values are linear RGB in the 0..65535 range.
    metadata:
        Optional metadata dictionary.  Recognised keys include ``make``,
        ``model``, ``unique_camera_model``, ``color_matrix1``,
        ``color_matrix2``, ``as_shot_neutral``, ``calibration_illuminant1``,
        ``calibration_illuminant2``, ``baseline_exposure``, ``software``,
        ``datetime``, ``orientation``, ``source_filename``,
        ``camera_serial``, ``xmp``, ``preview``, ``preview_max_size`` and
        ``preview_quality``.
    preview:
        Force the optional JPEG preview on/off.  ``None`` (default) uses
        ``metadata.get("preview", True)``.  A preview failure never prevents
        the main raw image from being written.
    preview_jpeg:
        Optional pre-encoded 8-bit JPEG preview supplied by the caller (for
        example a cv2/Pillow encoded rendering).  If omitted, the writer
        builds a preview from ``rgb16``.  Pass ``preview=False`` to suppress
        the preview entirely.
    """
    array = np.asarray(rgb16)
    if array.ndim != 3 or array.shape[2] != 3:
        raise ValueError(f"rgb16 must have shape (H, W, 3), got {array.shape}")
    if array.dtype != np.uint16:
        raise TypeError(f"rgb16 must be numpy.uint16, got {array.dtype}")
    height, width = int(array.shape[0]), int(array.shape[1])
    if height <= 0 or width <= 0:
        raise ValueError(f"rgb16 must not be empty, got {array.shape}")

    md = _normalise_metadata(metadata)
    use_preview = bool(md.get("preview", True)) if preview is None else bool(preview)

    if not use_preview:
        preview_jpeg = None
        preview_width = preview_height = 0
    else:
        if preview_jpeg is not None:
            try:
                preview_jpeg = bytes(preview_jpeg)
                if not (preview_jpeg.startswith(b"\xff\xd8") and preview_jpeg.endswith(b"\xff\xd9")):
                    raise ValueError("preview_jpeg is not a JPEG stream")
                preview_width, preview_height = _jpeg_dimensions(preview_jpeg)
            except Exception as exc:  # supplied preview is optional too
                logger.warning("Ignoring invalid preview_jpeg (%s); generating a preview", exc)
                preview_jpeg = None
        if preview_jpeg is None:
            try:
                preview_jpeg = _make_preview_jpeg(
                    array,
                    max_size=int(md.get("preview_max_size", 1024)),
                    quality=int(md.get("preview_quality", 90)),
                )
                if preview_jpeg is not None:
                    preview_width, preview_height = _jpeg_dimensions(preview_jpeg)
                else:
                    preview_width = preview_height = 0
            except Exception as exc:  # preview is optional: never fail the raw file
                logger.warning("DNG preview failed (%s); writing raw image only", exc)
                preview_jpeg = None
                preview_width = preview_height = 0

    # Keep the strip in little-endian byte order regardless of host endianness.
    data = np.ascontiguousarray(array, dtype="<u2")
    strip_byte_count = int(width) * int(height) * 3 * 2
    if strip_byte_count >= 2**32:
        raise ValueError("uncompressed image is too large for one TIFF strip (>4 GiB)")

    # ---- Layout pass ------------------------------------------------------
    # Place the raw image last; the optional preview is kept near the front so
    # that thumbnail readers do not have to seek past a large raw strip.
    provisional_raw_tags = _build_raw_ifd_tags(
        width=width,
        height=height,
        strip_offset=0,
        strip_byte_count=strip_byte_count,
        sub_ifd_offset=0 if preview_jpeg is not None else None,
        md=md,
    )
    ifd0_size = _ifd_size(provisional_raw_tags)
    ifd0_offset = 8
    sub_ifd_offset = ifd0_offset + ifd0_size

    if preview_jpeg is not None:
        provisional_preview_tags = _build_preview_ifd_tags(
            width=preview_width,
            height=preview_height,
            jpeg_offset=0,
            jpeg_length=len(preview_jpeg),
            orientation=md["orientation"],
        )
        sub_ifd_size = _ifd_size(provisional_preview_tags)
        preview_offset = _align(sub_ifd_offset + sub_ifd_size, 2)
        image_offset = _align(preview_offset + len(preview_jpeg), 4)
    else:
        sub_ifd_size = 0
        preview_offset = 0
        image_offset = _align(sub_ifd_offset, 4)

    # ---- Final tag values (offsets are now known) -------------------------
    raw_tags = _build_raw_ifd_tags(
        width=width,
        height=height,
        strip_offset=image_offset,
        strip_byte_count=strip_byte_count,
        sub_ifd_offset=sub_ifd_offset if preview_jpeg is not None else None,
        md=md,
    )
    raw_ifd_bytes = _build_ifd(raw_tags, ifd0_offset)
    if len(raw_ifd_bytes) != ifd0_size:  # pragma: no cover - internal invariant
        raise AssertionError("IFD0 size changed between layout and serialization")

    if preview_jpeg is not None:
        preview_tags = _build_preview_ifd_tags(
            width=preview_width,
            height=preview_height,
            jpeg_offset=preview_offset,
            jpeg_length=len(preview_jpeg),
            orientation=md["orientation"],
        )
        preview_ifd_bytes = _build_ifd(preview_tags, sub_ifd_offset)
        if len(preview_ifd_bytes) != sub_ifd_size:  # pragma: no cover
            raise AssertionError("SubIFD size changed between layout and serialization")
    else:
        preview_ifd_bytes = b""

    # ---- Write ------------------------------------------------------------
    destination = Path(path)
    if destination.parent and not destination.parent.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")

    tag_list = tuple(sorted(item.tag for item in raw_tags))
    try:
        with open(temporary, "wb") as handle:
            prefix = bytearray()
            prefix += b"II" + struct.pack("<H", 42) + struct.pack("<I", ifd0_offset)
            if len(prefix) != 8:  # pragma: no cover
                raise AssertionError("bad TIFF header length")
            prefix += raw_ifd_bytes
            if len(prefix) != sub_ifd_offset:  # pragma: no cover
                raise AssertionError("bad IFD0 size accounting")
            if preview_jpeg is not None:
                prefix += preview_ifd_bytes
                if len(prefix) > preview_offset:  # pragma: no cover
                    raise AssertionError("preview IFD overlaps preview data")
                prefix += b"\x00" * (preview_offset - len(prefix))
                prefix += preview_jpeg
                if len(prefix) > image_offset:  # pragma: no cover
                    raise AssertionError("preview data overlaps raw image")
            prefix += b"\x00" * (image_offset - len(prefix))
            handle.write(prefix)

            # Stream row by row to avoid duplicating a potentially huge image.
            for row in range(height):
                handle.write(data[row].tobytes())

        expected_size = image_offset + strip_byte_count
        written_size = temporary.stat().st_size
        if written_size != expected_size:  # pragma: no cover - I/O invariant
            raise IOError(f"written size {written_size} != expected {expected_size}")
        os.replace(temporary, destination)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise

    result = DNGWriteResult(
        path=str(destination),
        width=width,
        height=height,
        file_size=os.path.getsize(destination),
        image_offset=image_offset,
        image_bytes=strip_byte_count,
        preview_bytes=0 if preview_jpeg is None else len(preview_jpeg),
        tag_list=tag_list,
    )
    logger.debug(
        "Wrote %s (%dx%d, raw at %d, preview %d bytes)",
        destination,
        width,
        height,
        image_offset,
        result.preview_bytes,
    )
    return result


def write_bayer_dng(
    path: str | os.PathLike[str],
    raw16: np.ndarray,
    metadata: Mapping[str, Any] | None = None,
) -> DNGWriteResult:
    """Write a single-channel 16-bit CFA DNG (Bayer mosaic).

    This mode is intended for compatibility with RAW denoisers that refuse
    LinearRaw DNGs (Lightroom's AI Denoise, some DxO workflows).  The caller
    must provide an actual mosaic array (one colour per pixel).
    """
    array = np.asarray(raw16)
    if array.ndim != 2:
        raise ValueError(f"raw16 must have shape (H, W), got {array.shape}")
    if array.dtype != np.uint16:
        raise TypeError(f"raw16 must be numpy.uint16, got {array.dtype}")
    height, width = int(array.shape[0]), int(array.shape[1])
    if height <= 0 or width <= 0:
        raise ValueError("raw16 must not be empty")
    md = _normalise_metadata(metadata)
    strip_byte_count = width * height * 2
    data = np.ascontiguousarray(array, dtype="<u2")

    provisional = _build_bayer_ifd_tags(width=width, height=height, strip_offset=0,
                                        strip_byte_count=strip_byte_count,
                                        sub_ifd_offset=None, md=md)
    ifd0_offset = 8
    ifd0_size = _ifd_size(provisional)
    image_offset = _align(ifd0_offset + ifd0_size, 4)
    tags = _build_bayer_ifd_tags(width=width, height=height, strip_offset=image_offset,
                                 strip_byte_count=strip_byte_count,
                                 sub_ifd_offset=None, md=md)
    ifd_bytes = _build_ifd(tags, ifd0_offset)
    if len(ifd_bytes) != ifd0_size:  # pragma: no cover
        raise AssertionError("Bayer IFD size changed between layout and serialization")

    destination = Path(path)
    if destination.parent and not destination.parent.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    try:
        with open(temporary, "wb") as handle:
            prefix = bytearray(b"II" + struct.pack("<H", 42) + struct.pack("<I", ifd0_offset))
            prefix += ifd_bytes
            prefix += b"\x00" * (image_offset - len(prefix))
            handle.write(prefix)
            for row in range(height):
                handle.write(data[row].tobytes())
        expected = image_offset + strip_byte_count
        if temporary.stat().st_size != expected:  # pragma: no cover
            raise IOError("Bayer DNG size mismatch")
        os.replace(temporary, destination)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    return DNGWriteResult(path=str(destination), width=width, height=height,
                          file_size=os.path.getsize(destination), image_offset=image_offset,
                          image_bytes=strip_byte_count, preview_bytes=0,
                          tag_list=tuple(sorted(t.tag for t in tags)))


# Friendly alias for callers that use the shorter name.
write_dng = write_linear_dng


