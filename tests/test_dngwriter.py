#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Tests for :mod:`avata360.dngwriter`.

The tests are deliberately dependency-light: ``rawpy`` is used to check that
LibRaw can decode the produced DNG, and a small self-contained TIFF parser
checks the exact on-disk tags, offsets and strip payload.
"""

from __future__ import annotations

import io
import struct
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from avata360 import dngwriter  # noqa: E402
from avata360.dngwriter import write_linear_dng  # noqa: E402

rawpy = pytest.importorskip("rawpy")

# TIFF field type -> byte size
_TYPE_SIZE = {
    1: 1,   # BYTE
    2: 1,   # ASCII
    3: 2,   # SHORT
    4: 4,   # LONG
    5: 8,   # RATIONAL
    6: 1,   # SBYTE
    7: 1,   # UNDEFINED
    8: 2,   # SSHORT
    9: 4,   # SLONG
    10: 8,  # SRATIONAL
    11: 4,  # FLOAT
    12: 8,  # DOUBLE
    13: 4,  # IFD
}


def _decode_values(typ: int, count: int, raw: bytes):
    if typ == 2:
        return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
    if typ in (1, 7):
        return tuple(raw)
    if typ == 6:
        return struct.unpack("<%db" % count, raw)
    if typ == 3:
        return struct.unpack("<%dH" % count, raw)
    if typ == 8:
        return struct.unpack("<%dh" % count, raw)
    if typ in (4, 13):
        return struct.unpack("<%dI" % count, raw)
    if typ == 9:
        return struct.unpack("<%di" % count, raw)
    if typ == 5:
        values = struct.unpack("<%dI" % (count * 2), raw)
        return tuple(values[i] / values[i + 1] if values[i + 1] else float("nan")
                     for i in range(0, len(values), 2))
    if typ == 10:
        values = struct.unpack("<%di" % (count * 2), raw)
        return tuple(values[i] / values[i + 1] if values[i + 1] else float("nan")
                     for i in range(0, len(values), 2))
    if typ == 11:
        return struct.unpack("<%df" % count, raw)
    if typ == 12:
        return struct.unpack("<%dd" % count, raw)
    raise AssertionError(f"unsupported TIFF type in test parser: {typ}")


class TiffFile:
    """Tiny little-endian TIFF reader used only by the tests."""

    def __init__(self, path: Path):
        self.path = path
        self.data = path.read_bytes()

    def parse_ifd(self, offset: int):
        data = self.data
        assert 0 <= offset <= len(data) - 2
        count = struct.unpack_from("<H", data, offset)[0]
        entries = {}
        order = []
        for index in range(count):
            pos = offset + 2 + 12 * index
            tag, typ, value_count = struct.unpack_from("<HHI", data, pos)
            assert tag not in entries, f"duplicate tag {tag}"
            order.append(tag)
            size = _TYPE_SIZE[typ] * value_count
            if size <= 4:
                raw = data[pos + 8:pos + 8 + size]
            else:
                value_offset = struct.unpack_from("<I", data, pos + 8)[0]
                assert value_offset % 2 == 0, f"tag {tag} value offset is not word aligned"
                assert value_offset + size <= len(data), f"tag {tag} value out of file"
                raw = data[value_offset:value_offset + size]
            assert len(raw) == size
            entries[tag] = {
                "type": typ,
                "count": value_count,
                "values": _decode_values(typ, value_count, raw),
                "raw": raw,
            }
        next_offset = struct.unpack_from("<I", data, offset + 2 + 12 * count)[0]
        return entries, order, next_offset

    def ifd0(self):
        header = self.data[:8]
        assert header[:2] == b"II", "DNG must be little-endian"
        magic, first_ifd = struct.unpack("<HI", header[2:8])
        assert magic == 42
        entries, order, next_offset = self.parse_ifd(first_ifd)
        return entries, order, next_offset, first_ifd


def _gradient(h: int = 48, w: int = 64) -> np.ndarray:
    x = np.linspace(0, 65535, w, dtype=np.uint16)
    y = np.linspace(0, 65535, h, dtype=np.uint16)
    rgb = np.empty((h, w, 3), dtype=np.uint16)
    rgb[..., 0] = x[None, :]
    rgb[..., 1] = y[:, None]
    rgb[..., 2] = ((x[None, :].astype(np.uint32) + y[:, None].astype(np.uint32)) // 2).astype(np.uint16)
    return rgb


COLOR_MATRIX_1 = (
    (0.9336, -0.3405, 0.0014),
    (-0.7320, 1.4779, 0.2763),
    (-0.0914, 0.1171, 0.6045),
)
COLOR_MATRIX_2 = (
    (0.8139, -0.2171, -0.0663),
    (-0.8747, 1.6541, 0.2295),
    (-0.1925, 0.2008, 0.8093),
)


def _metadata(**overrides):
    metadata = {
        "make": "TestMake",
        "model": "TestCam",
        "unique_camera_model": "TestCam LinearRaw",
        "color_matrix1": COLOR_MATRIX_1,
        "color_matrix2": COLOR_MATRIX_2,
        "as_shot_neutral": (0.550538, 1.0, 0.737752),
        "calibration_illuminant1": 17,
        "calibration_illuminant2": 21,
        "baseline_exposure": 0.0,
        "software": "avata360-studio test",
        "datetime": "2026-11-30 19:30:00",
        "orientation": 1,
        "source_filename": "gradient.tif",
        "camera_serial": "TEST123456",
    }
    metadata.update(overrides)
    return metadata


def _write(tmp_path: Path, name: str = "gradient.dng", **kwargs):
    rgb = _gradient()
    path = tmp_path / name
    result = write_linear_dng(path, rgb, _metadata(**kwargs.pop("metadata", {})), **kwargs)
    return path, rgb, result


def test_write_and_rawpy_open(tmp_path: Path):
    path, rgb, result = _write(tmp_path)

    assert path.exists()
    assert result.width == 64
    assert result.height == 48
    assert result.file_size == path.stat().st_size
    assert result.image_bytes == 64 * 48 * 3 * 2
    assert result.preview_bytes > 0
    assert 50706 in result.tag_list

    with rawpy.imread(str(path)) as raw:
        sizes = raw.sizes
        assert (sizes.raw_width, sizes.raw_height) == (64, 48)
        assert (sizes.width, sizes.height) == (64, 48)
        assert raw.num_colors == 3
        assert raw.white_level == 65535
        assert list(raw.black_level_per_channel[:3]) == [0, 0, 0]

        raw_image = raw.raw_image
        assert raw_image.dtype == np.uint16
        assert raw_image.shape[0] == 48 and raw_image.shape[1] == 64
        assert raw_image.shape[2] >= 3
        # LibRaw returns the unprocessed LinearRaw samples in the first three
        # channels; the fourth (if any) is padding.
        diff = raw_image[:, :, :3].astype(np.int32) - rgb.astype(np.int32)
        assert int(np.abs(diff).max()) <= 1, f"raw sample mismatch: max {np.abs(diff).max()}"

        # A post-processed render should also round-trip closely because the
        # test metadata uses an identity-like baseline exposure of -0.5 EV.
        rendered = raw.postprocess(
            no_auto_bright=True,
            output_bps=16,
            gamma=(1, 1),
            output_color=rawpy.ColorSpace.raw,
            user_wb=[1, 1, 1, 1],
            use_camera_wb=False,
        )
        assert rendered.shape == (48, 64, 3)
        rendered_diff = rendered.astype(np.int32) - rgb.astype(np.int32)
        # With identity matrices, neutral white balance and gamma=(1,1) the
        # render should reproduce the linear input up to rounding.
        assert int(np.abs(rendered_diff).max()) <= 2

        thumb = raw.extract_thumb()
        assert thumb.format == rawpy.ThumbFormat.JPEG
        assert bytes(thumb.data[:2]) == b"\xff\xd8"


def test_tiff_tags_offsets_and_preview(tmp_path: Path):
    path, rgb, result = _write(tmp_path, metadata={"baseline_exposure": -0.5})
    tiff = TiffFile(path)
    entries, order, next_ifd, first_ifd = tiff.ifd0()

    assert first_ifd == 8
    assert next_ifd == 0
    assert order == sorted(order), "IFD entries must be sorted by tag id"

    assert entries[256]["values"] == (64,)          # ImageWidth
    assert entries[257]["values"] == (48,)          # ImageLength
    assert entries[258]["values"] == (16, 16, 16)   # BitsPerSample
    assert entries[259]["values"] == (1,)           # Compression = none
    assert entries[262]["values"] == (34892,)       # LinearRaw
    assert entries[277]["values"] == (3,)           # SamplesPerPixel
    assert entries[278]["values"] == (48,)          # RowsPerStrip
    assert entries[284]["values"] == (1,)           # PlanarConfiguration = chunky
    assert entries[274]["values"] == (1,)           # Orientation

    assert entries[50706]["type"] == 1 and entries[50706]["values"] == (1, 4, 0, 0)
    assert entries[50707]["type"] == 1 and entries[50707]["values"] == (1, 1, 0, 0)
    assert entries[50708]["values"] == "TestCam LinearRaw"
    assert entries[50735]["values"] == "TEST123456"  # CameraSerialNumber
    assert entries[50714]["values"] == (0.0, 0.0, 0.0)  # BlackLevel
    assert entries[50717]["values"] == (65535, 65535, 65535)
    assert entries[50719]["values"] == (0.0, 0.0)       # DefaultCropOrigin
    assert entries[50720]["values"] == (64.0, 48.0)     # DefaultCropSize
    assert entries[50829]["values"] == (0, 0, 48, 64)   # ActiveArea
    assert entries[50778]["values"] == (17,)
    assert entries[50779]["values"] == (21,)
    assert entries[50730]["values"] == (-0.5,)          # BaselineExposure
    assert entries[50731]["values"] == (1.0,)           # BaselineNoise
    assert entries[50732]["values"] == (1.0,)           # BaselineSharpness
    assert entries[50734]["values"] == (1.0,)           # LinearResponseLimit

    # Type checks for the DNG-specific tags.
    assert entries[50721]["type"] == 10 and entries[50721]["count"] == 9
    assert entries[50722]["type"] == 10 and entries[50722]["count"] == 9
    assert entries[50728]["type"] == 5 and entries[50728]["count"] == 3
    assert entries[50717]["type"] == 3 and entries[50717]["count"] == 3
    assert entries[50829]["type"] == 4 and entries[50829]["count"] == 4

    cm1 = entries[50721]["values"]
    cm2 = entries[50722]["values"]
    assert cm1 == pytest.approx(tuple(v for row in COLOR_MATRIX_1 for v in row), abs=2e-6)
    assert cm2 == pytest.approx(tuple(v for row in COLOR_MATRIX_2 for v in row), abs=2e-6)
    assert entries[50728]["values"] == pytest.approx((0.550538, 1.0, 0.737752), abs=2e-6)

    # The uncompressed strip payload must be byte-identical to the input.
    strip_offset = entries[273]["values"][0]
    strip_count = entries[279]["values"][0]
    assert strip_count == 64 * 48 * 3 * 2
    expected = np.ascontiguousarray(rgb, dtype="<u2").tobytes()
    assert tiff.data[strip_offset:strip_offset + strip_count] == expected
    assert result.image_offset == strip_offset

    # The optional preview SubIFD must exist and contain a valid JPEG.
    assert 330 in entries
    sub_offset = entries[330]["values"][0]
    assert 0 < sub_offset < len(tiff.data)
    sub, sub_order, sub_next = tiff.parse_ifd(sub_offset)
    assert sub_next == 0
    assert sub_order == sorted(sub_order)
    assert sub[254]["values"] == (1,)       # reduced-resolution image
    assert sub[259]["values"] == (7,)       # JPEG compression
    assert sub[262]["values"] == (6,)       # YCbCr
    assert sub[258]["values"] == (8, 8, 8)
    assert sub[277]["values"] == (3,)
    assert sub[284]["values"] == (1,)
    assert (sub[256]["values"][0], sub[257]["values"][0]) == (64, 48)
    jpeg_offset = sub[273]["values"][0]
    jpeg_count = sub[279]["values"][0]
    jpeg = tiff.data[jpeg_offset:jpeg_offset + jpeg_count]
    assert jpeg[:2] == b"\xff\xd8" and jpeg[-2:] == b"\xff\xd9"

    from PIL import Image
    with Image.open(io.BytesIO(jpeg)) as preview:
        assert preview.size == (64, 48)
        assert preview.mode == "RGB"


def test_external_preview_jpeg(tmp_path: Path):
    """project.py supplies a cv2-encoded preview; the writer must use it."""
    from PIL import Image

    rgb = _gradient()
    preview = Image.fromarray(np.full((24, 32, 3), 128, dtype=np.uint8), mode="RGB")
    buffer = io.BytesIO()
    preview.save(buffer, format="JPEG", quality=80)
    external_jpeg = buffer.getvalue()

    path = tmp_path / "external_preview.dng"
    result = write_linear_dng(path, rgb, _metadata(), preview_jpeg=external_jpeg)
    assert result.preview_bytes == len(external_jpeg)

    tiff = TiffFile(path)
    entries, _, _, _ = tiff.ifd0()
    sub_offset = entries[330]["values"][0]
    sub, _, _ = tiff.parse_ifd(sub_offset)
    assert (sub[256]["values"][0], sub[257]["values"][0]) == (32, 24)
    jpeg_offset = sub[273]["values"][0]
    jpeg_count = sub[279]["values"][0]
    assert tiff.data[jpeg_offset:jpeg_offset + jpeg_count] == external_jpeg


def test_write_without_preview(tmp_path: Path):
    path, rgb, result = _write(tmp_path, name="no_preview.dng", preview=False)
    assert result.preview_bytes == 0

    tiff = TiffFile(path)
    entries, _, _, _ = tiff.ifd0()
    assert 330 not in entries
    assert 273 in entries
    with rawpy.imread(str(path)) as raw:
        assert (raw.sizes.raw_width, raw.sizes.raw_height) == (64, 48)
        diff = raw.raw_image[:, :, :3].astype(np.int32) - rgb.astype(np.int32)
        assert int(np.abs(diff).max()) <= 1


def test_preview_failure_is_non_fatal(tmp_path: Path, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("simulated preview encoder failure")

    monkeypatch.setattr(dngwriter, "_make_preview_jpeg", _boom)
    path, rgb, result = _write(tmp_path, name="preview_failed.dng")
    assert path.exists()
    assert result.preview_bytes == 0
    entries, _, _, _ = TiffFile(path).ifd0()
    assert 330 not in entries
    with rawpy.imread(str(path)) as raw:
        assert (raw.sizes.raw_width, raw.sizes.raw_height) == (64, 48)
        assert raw.raw_image.shape[2] >= 3


def test_input_validation(tmp_path: Path):
    with pytest.raises(TypeError):
        write_linear_dng(tmp_path / "bad.dng", np.zeros((8, 8, 3), dtype=np.uint8), _metadata())
    with pytest.raises(ValueError):
        write_linear_dng(tmp_path / "bad.dng", np.zeros((8, 8, 4), dtype=np.uint16), _metadata())
    with pytest.raises(ValueError):
        write_linear_dng(
            tmp_path / "bad.dng",
            np.zeros((8, 8, 3), dtype=np.uint16),
            _metadata(orientation=9),
        )
    assert dngwriter.write_dng is dngwriter.write_linear_dng
