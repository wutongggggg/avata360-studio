# -*- coding: utf-8 -*-
"""Minimal TIFF/DNG parser and reader used by Avata360 Studio.

It deliberately avoids external EXIF libraries: DJI's DNG files use a small,
well defined subset of TIFF/DNG tags and we need to show *exactly* what is in
the file to the user.
"""
from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

try:
    import rawpy
except Exception:  # pragma: no cover
    rawpy = None

TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
TYPE_NAME = {1: 'BYTE', 2: 'ASCII', 3: 'SHORT', 4: 'LONG', 5: 'RATIONAL', 6: 'SBYTE',
             7: 'UNDEFINED', 8: 'SSHORT', 9: 'SLONG', 10: 'SRATIONAL', 11: 'FLOAT',
             12: 'DOUBLE', 13: 'IFD'}

TAG_NAMES = {
    254: 'NewSubfileType', 256: 'ImageWidth', 257: 'ImageLength', 258: 'BitsPerSample',
    259: 'Compression', 262: 'PhotometricInterpretation', 271: 'Make', 272: 'Model',
    273: 'StripOffsets', 274: 'Orientation', 277: 'SamplesPerPixel', 278: 'RowsPerStrip',
    279: 'StripByteCounts', 284: 'PlanarConfiguration', 305: 'Software', 306: 'DateTime',
    315: 'Artist', 322: 'TileWidth', 323: 'TileLength', 324: 'TileOffsets',
    325: 'TileByteCounts', 330: 'SubIFDs', 529: 'YCbCrCoefficients',
    530: 'ReferenceBlackWhite', 700: 'XMP', 33421: 'CFARepeatPatternDim',
    33422: 'CFAPattern', 34665: 'ExifIFD', 34853: 'GPSIFD', 37500: 'MakerNote',
    40092: 'DJI_Tag40092', 40094: 'DJI_Tag40094',
    50706: 'DNGVersion', 50707: 'DNGBackwardVersion', 50708: 'UniqueCameraModel',
    50710: 'CFAPlaneColor', 50711: 'CFALayout', 50713: 'BlackLevelRepeatDim',
    50714: 'BlackLevel', 50717: 'WhiteLevel', 50718: 'DefaultScale',
    50719: 'DefaultCropOrigin', 50720: 'DefaultCropSize', 50721: 'ColorMatrix1',
    50722: 'ColorMatrix2', 50727: 'AnalogBalance', 50728: 'AsShotNeutral',
    50730: 'BaselineExposure', 50731: 'BaselineNoise', 50732: 'BaselineSharpness',
    50734: 'LinearResponseLimit', 50735: 'CameraSerialNumber', 50736: 'LensInfo',
    50739: 'ShadowScale', 50740: 'DNGPrivateData', 50778: 'CalibrationIlluminant1',
    50779: 'CalibrationIlluminant2', 50780: 'BestQualityScale',
    50781: 'RawDataUniqueID', 50827: 'OriginalRawFileName', 50829: 'ActiveArea',
    50936: 'ProfileName', 50937: 'ProfileHueSatMapDims', 50940: 'ProfileToneCurve',
    50941: 'ProfileEmbedPolicy', 51022: 'PreviewImageBlob',
}
PHOTOMETRIC_NAMES = {
    0: 'WhiteIsZero', 1: 'BlackIsZero', 2: 'RGB', 3: 'Palette', 5: 'CMYK',
    6: 'YCbCr', 32803: 'CFA (Bayer)', 34892: 'LinearRaw', 32844: 'LogL',
    32845: 'LogLuv',
}
COMPRESSION_NAMES = {1: 'Uncompressed', 5: 'LZW', 6: 'JPEG (old)', 7: 'JPEG / Lossless JPEG',
                     8: 'Deflate / ZIP', 32773: 'PackBits'}
ILLUMINANT_NAMES = {1: 'Daylight', 2: 'Fluorescent', 3: 'Tungsten', 4: 'Flash',
                    9: 'Fine weather', 10: 'Cloudy', 11: 'Shade', 17: 'Standard Light A',
                    18: 'Standard Light B', 19: 'Standard Light C', 20: 'D55', 21: 'D65',
                    22: 'D75', 23: 'D50', 24: 'ISO studio tungsten'}


def _read_varint(buf: bytes, i: int) -> Tuple[int, int]:
    r = 0
    s = 0
    while i < len(buf):
        c = buf[i]
        i += 1
        r |= (c & 0x7F) << s
        if not (c & 0x80):
            return r, i
        s += 7
    raise ValueError('truncated varint')


def _decode_value(data: bytes, endian: str, typ: int, count: int, field_off: int):
    size = TYPE_SIZE.get(typ, 1) * count
    if size <= 4:
        buf = data[field_off:field_off + 4][:size]
    else:
        ptr = struct.unpack(endian + 'I', data[field_off:field_off + 4])[0]
        buf = data[ptr:ptr + size]
    if len(buf) < size:
        return None
    fmtmap = {1: 'B', 2: 'c', 3: 'H', 4: 'I', 5: 'II', 6: 'b', 7: 'B', 8: 'h',
              9: 'i', 10: 'ii', 11: 'f', 12: 'd', 13: 'I'}
    fmt = endian + fmtmap.get(typ, 'B') * count
    try:
        vals = struct.unpack(fmt, buf)
    except Exception:
        return None
    if typ == 2:
        raw = b''.join(vals) if count > 1 else vals[0]
        return raw.decode('utf-8', 'replace').split('\x00')[0]
    if typ in (5, 10):
        out = []
        for k in range(0, len(vals), 2):
            den = vals[k + 1]
            out.append(vals[k] / den if den else None)
        return out
    return list(vals)


@dataclass
class IFD:
    offset: int
    tags: Dict[int, dict] = field(default_factory=dict)

    def get(self, tag: int, default=None):
        t = self.tags.get(tag)
        return t['value'] if t else default

    def scalar(self, tag: int, default=None):
        v = self.get(tag, default)
        if isinstance(v, (list, tuple)):
            return v[0] if len(v) == 1 else v
        return v

    def text(self, tag: int, default='') -> str:
        v = self.get(tag, default)
        return v if isinstance(v, str) else default


def read_preview_bytes(path: str, prefer_large: bool = True) -> Optional[bytes]:
    """Read an embedded JPEG preview using only the IFD headers + JPEG bytes.

    This intentionally avoids loading a 70 MB DNG just to show a filmstrip
    thumbnail.  It understands the normal IFD0/SubIFDs layout used by the
    DJI Avata 360 files.
    """
    try:
        with open(path, 'rb') as f:
            head = f.read(8)
            if len(head) < 8 or head[:2] not in (b'II', b'MM'):
                return None
            endian = '<' if head[:2] == b'II' else '>'
            first_ifd = struct.unpack(endian + 'I', head[4:8])[0]
            f.seek(0, os.SEEK_END)
            file_size = f.tell()

            def read_ifd(off):
                f.seek(off)
                raw = f.read(2)
                if len(raw) < 2:
                    return {}
                n = struct.unpack(endian + 'H', raw)[0]
                table = f.read(n * 12)
                tags = {}
                for i in range(n):
                    e = i * 12
                    if e + 12 > len(table):
                        break
                    tag, typ, count = struct.unpack(endian + 'HHI', table[e:e + 8])
                    size = TYPE_SIZE.get(typ, 1) * count
                    if size <= 4:
                        value = table[e + 8:e + 8 + size]
                        offset = None
                    else:
                        offset = struct.unpack(endian + 'I', table[e + 8:e + 12])[0]
                        value = None
                    tags[tag] = (typ, count, value, offset)
                return tags

            root = read_ifd(first_ifd)
            ifds = [root]
            subs = root.get(330)
            if subs:
                ptr = subs[3] if subs[3] is not None else None
                if ptr is None:
                    # count 1 inline in value bytes
                    ptr = struct.unpack(endian + 'I', subs[2][:4])[0] if subs[2] else None
                if ptr:
                    f.seek(ptr)
                    # count read from tag itself
                    cnt = subs[1]
                    if cnt > 1:
                        f.seek(ptr)
                        raw = f.read(cnt * 4)
                        offsets = list(struct.unpack(endian + '%dI' % cnt, raw))
                    else:
                        offsets = [ptr]
                    for off in offsets:
                        try:
                            ifds.append(read_ifd(off))
                        except Exception:
                            pass

            candidates = []
            for tags in ifds:
                if 256 not in tags or 257 not in tags or 259 not in tags:
                    continue
                typ, cnt, val, off = tags[256]
                w = struct.unpack(endian + ('H' if typ == 3 else 'I'), val[:2 if typ == 3 else 4])[0]
                typ, cnt, val, off = tags[257]
                h = struct.unpack(endian + ('H' if typ == 3 else 'I'), val[:2 if typ == 3 else 4])[0]
                compression = struct.unpack(endian + 'H', tags[259][2][:2])[0]
                photometric = struct.unpack(endian + 'H', tags[262][2][:2])[0] if 262 in tags else 0
                if compression != 7 or photometric != 6:
                    continue
                # strip offset/count
                if 273 not in tags or 279 not in tags:
                    continue
                so = tags[273]
                sc = tags[279]
                sptr = struct.unpack(endian + 'I', so[2][:4])[0] if so[3] is None else so[3]
                ssize = struct.unpack(endian + 'I', sc[2][:4])[0] if sc[3] is None else sc[3]
                if ssize <= 0 or sptr <= 0 or sptr + ssize > file_size:
                    continue
                candidates.append((w * h, sptr, ssize))
            if not candidates:
                return None
            candidates.sort(key=lambda x: x[0], reverse=prefer_large)
            _, off, size = candidates[0]
            f.seek(off)
            data = f.read(size)
            return data if data.startswith(b'\xff\xd8') else None
    except Exception:
        return None


class DNGFile:
    """Parse one DJI DNG file and expose metadata / pixels."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.file_size = os.path.getsize(self.path)
        self._data: Optional[bytes] = None
        self.ifds: List[IFD] = []
        self.main_ifd: Optional[IFD] = None
        self._parse()

    # ------------------------------------------------------------------ parse
    def _parse(self):
        with open(self.path, 'rb') as f:
            data = f.read()
        self._data = data
        if data[:2] not in (b'II', b'MM'):
            raise ValueError('Not a TIFF/DNG file: %s' % self.path)
        self.endian = '<' if data[:2] == b'II' else '>'
        magic, first_ifd = struct.unpack(self.endian + 'HI', data[2:8])
        if magic != 42:
            raise ValueError('Bad TIFF magic: %d' % magic)
        seen = set()

        def walk(off: int):
            if not off or off in seen or off >= len(data):
                return
            seen.add(off)
            n = struct.unpack(self.endian + 'H', data[off:off + 2])[0]
            ifd = IFD(off)
            for i in range(n):
                e = off + 2 + i * 12
                if e + 12 > len(data):
                    break
                tag, typ, count = struct.unpack(self.endian + 'HHI', data[e:e + 8])
                val = _decode_value(data, self.endian, typ, count, e + 8)
                ifd.tags[tag] = dict(tag=tag, type=typ, count=count, value=val,
                                     field_off=e + 8,
                                     type_name=TYPE_NAME.get(typ, str(typ)),
                                     name=TAG_NAMES.get(tag, 'Tag-%d' % tag))
            self.ifds.append(ifd)
            for sub in (ifd.get(330) or []):
                walk(int(sub))
            nxt = off + 2 + n * 12
            if nxt + 4 <= len(data):
                walk(struct.unpack(self.endian + 'I', data[nxt:nxt + 4])[0])

        walk(first_ifd)
        # EXIF and GPS IFDs are pointed to by tags 34665 / 34853 and are not SubIFDs
        if self.ifds:
            for tag in (34665, 34853):
                ptr = self.ifds[0].get(tag)
                if isinstance(ptr, list) and ptr:
                    walk(int(ptr[0]))
                elif isinstance(ptr, int):
                    walk(ptr)
        # main image = largest CFA / LinearRaw IFD
        candidates = [x for x in self.ifds if x.scalar(262) in (32803, 34892)]
        if not candidates:
            candidates = [x for x in self.ifds if (x.scalar(256) or 0) > 512]
        self.main_ifd = max(candidates, key=lambda x: (x.scalar(256) or 0) * (x.scalar(257) or 0))

    # --------------------------------------------------------------- metadata
    @property
    def width(self) -> int:
        return int(self.main_ifd.scalar(256))

    @property
    def height(self) -> int:
        return int(self.main_ifd.scalar(257))

    @property
    def bits_per_sample(self):
        v = self.main_ifd.get(258)
        return tuple(v) if isinstance(v, list) else (v,)

    @property
    def compression(self) -> int:
        return int(self.main_ifd.scalar(259))

    @property
    def photometric(self) -> int:
        return int(self.main_ifd.scalar(262))

    @property
    def cfa_pattern(self) -> str:
        v = self.main_ifd.get(33422)
        if not v:
            return ''
        # CFAPlaneColor maps plane index -> color (0=R,1=G,2=B)
        planes = self.main_ifd.get(50710) or [0, 1, 2]
        letters = {0: 'R', 1: 'G', 2: 'B'}
        return ''.join(letters.get(planes[int(p)], '?') if int(p) < len(planes) else '?' for p in v)

    @property
    def cfa_pattern_raw(self):
        v = self.main_ifd.get(33422)
        return tuple(int(x) for x in v) if v else ()

    @property
    def black_level(self):
        v = self.main_ifd.get(50714)
        if isinstance(v, list):
            return [float(x) for x in v]
        return [float(v)] if v is not None else []

    @property
    def white_level(self):
        v = self.main_ifd.get(50717)
        if isinstance(v, list):
            return [float(x) for x in v]
        return [float(v)] if v is not None else []

    @property
    def active_area(self):
        return self.main_ifd.get(50829)

    @property
    def default_crop_size(self):
        return self.main_ifd.get(50720)

    def _matrix(self, tag: int) -> Optional[np.ndarray]:
        v = self._root_value(tag)
        if not v or len(v) != 9:
            return None
        return np.array(v, dtype=np.float64).reshape(3, 3)

    @property
    def color_matrix1(self) -> Optional[np.ndarray]:
        return self._matrix(50721)

    @property
    def color_matrix2(self) -> Optional[np.ndarray]:
        return self._matrix(50722)

    @property
    def as_shot_neutral(self) -> Optional[np.ndarray]:
        v = self._root_value(50728)
        return np.array(v, dtype=np.float64) if v else None

    @property
    def profile_tone_curve(self):
        v = self._root_value(50940)
        return list(v) if isinstance(v, (list, tuple)) else None

    @property
    def baseline_exposure(self) -> float:
        v = self._root_value(50730)
        if isinstance(v, list) and v:
            return float(v[0])
        return float(v) if v is not None else 0.0

    @property
    def calibration_illuminant1(self) -> int:
        v = self._root_value(50778)
        return int(v[0] if isinstance(v, list) else v) if v is not None else 21

    @property
    def calibration_illuminant2(self) -> int:
        v = self._root_value(50779)
        return int(v[0] if isinstance(v, list) else v) if v is not None else 21

    @property
    def make(self) -> str:
        return self._root_text(271)

    @property
    def model(self) -> str:
        return self._root_text(272)

    def _root_text(self, tag: int) -> str:
        if not self.ifds:
            return ''
        return self.ifds[0].text(tag)

    def _root_value(self, tag: int, default=None):
        for ifd in self.ifds[:2]:
            v = ifd.get(tag)
            if v is not None:
                return v
        return default

    def _root_scalar(self, tag: int, default=None):
        v = self._root_value(tag, default)
        if isinstance(v, (list, tuple)):
            return v[0] if len(v) == 1 else v
        return v

    @property
    def unique_camera_model(self) -> str:
        return self._root_value(50708) or self._root_text(272)

    @property
    def software(self) -> str:
        return self._root_text(305)

    @property
    def datetime(self) -> str:
        return self._root_text(306)

    @property
    def camera_serial(self) -> str:
        return str(self._root_scalar(50735) or '')

    @property
    def dng_version(self) -> str:
        v = self._root_value(50706)
        return '.'.join(str(int(x)) for x in v) if v else ''

    @property
    def xmp_text(self) -> str:
        root = self.ifds[0] if self.ifds else None
        v = root.get(700) if root else None
        if not v:
            return ''
        if isinstance(v, list):
            try:
                return bytes(v).decode('utf-8', 'replace')
            except Exception:
                return ''
        return ''

    @property
    def xmp(self) -> Dict[str, str]:
        txt = self.xmp_text
        out = {}
        for m in re.finditer(r'([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)="([^"]*)"', txt):
            ns, key, val = m.groups()
            out['%s:%s' % (ns, key)] = val
        return out

    @property
    def exif(self) -> Dict[str, object]:
        ifd = self._find_ifd_by_tag(34665)
        if not ifd:
            return {}
        out = {}
        names = {33434: 'ExposureTime', 33437: 'FNumber', 34855: 'ISO',
                 36867: 'DateTimeOriginal', 37386: 'FocalLength', 42036: 'LensModel'}
        for tag, name in names.items():
            v = ifd.get(tag)
            if v is not None:
                out[name] = v[0] if isinstance(v, list) and len(v) == 1 else v
        return out

    def _find_ifd_by_tag(self, tag: int) -> Optional[IFD]:
        root = self.ifds[0] if self.ifds else None
        if not root:
            return None
        ptr = root.get(tag)
        if isinstance(ptr, list) and ptr:
            ptr = ptr[0]
        if ptr:
            for ifd in self.ifds:
                if ifd.offset == int(ptr):
                    return ifd
        return None

    @property
    def previews(self) -> List[dict]:
        out = []
        for idx, ifd in enumerate(self.ifds):
            if ifd is self.main_ifd:
                continue
            w, h = ifd.scalar(256), ifd.scalar(257)
            if not w or not h:
                continue
            offs = ifd.get(273) or []
            counts = ifd.get(279) or []
            if not isinstance(offs, list):
                offs = [offs]
            if not isinstance(counts, list):
                counts = [counts]
            if len(offs) != 1 or len(counts) != 1:
                continue
            ifd_name = 'IFD%d' % idx
            out.append(dict(index=idx, ifd_name=ifd_name, width=int(w), height=int(h),
                            compression=int(ifd.scalar(259) or 0),
                            photometric=int(ifd.scalar(262) or 0),
                            offset=int(offs[0]), length=int(counts[0]),
                            bits=int((ifd.get(258) or [8])[0])))
        return out

    def preview_jpeg(self, which: str = 'large') -> Optional[bytes]:
        prevs = [p for p in self.previews if p['compression'] == 7 and p['photometric'] == 6]
        if not prevs:
            return None
        prevs.sort(key=lambda p: p['width'] * p['height'])
        p = prevs[-1] if which == 'large' else prevs[0]
        data = self._data or open(self.path, 'rb').read()
        return data[p['offset']:p['offset'] + p['length']]

    def private_data_info(self) -> Dict[str, object]:
        v = self._root_value(50740)
        if not v:
            return {}
        if isinstance(v, list):
            b = bytes(v)
        else:
            b = b''
        head = b[:32]
        asc = ''.join(chr(c) if 32 <= c < 127 else '.' for c in head)
        return dict(length=len(b), head_ascii=asc, has_ae_dbg=b.startswith(b'[ae_dbg_info:'))

    def raw_tile_info(self) -> Dict[str, object]:
        """Inspect the first Tile/Strip payload and parse a lossless-JPEG SOF marker."""
        if not self.main_ifd:
            return {}
        offs = self.main_ifd.get(324) or self.main_ifd.get(273)
        counts = self.main_ifd.get(325) or self.main_ifd.get(279)
        if isinstance(offs, list):
            offs = offs[0] if offs else None
        if isinstance(counts, list):
            counts = counts[0] if counts else None
        if not offs or not counts:
            return {}
        data = self._data or b''
        head = data[int(offs):int(offs) + min(256, int(counts))]
        info = dict(offset=int(offs), length=int(counts), sof=None)
        i = 0
        while i + 9 < len(head):
            if head[i] == 0xFF and head[i + 1] in (0xC0, 0xC1, 0xC2, 0xC3):
                ln = int.from_bytes(head[i + 2:i + 4], 'big')
                precision = head[i + 4]
                height = int.from_bytes(head[i + 5:i + 7], 'big')
                width = int.from_bytes(head[i + 7:i + 9], 'big')
                info['sof'] = dict(marker='SOF%d' % (head[i + 1] - 0xC0), precision=precision,
                                   width=width, height=height, length=ln)
                break
            i += 1
        return info

    def makernote_info(self) -> Dict[str, object]:
        exif = self._find_ifd_by_tag(34665)
        if not exif:
            return {}
        mn = exif.get(37500)
        if not isinstance(mn, list):
            return {}
        b = bytes(mn)
        return dict(length=len(b), head_hex=b[:16].hex(' '))

    # --------------------------------------------------------------- summary
    def summary_rows(self) -> List[Tuple[str, str, str]]:
        """Return (section, key, value) rows for UI/report."""
        def fmt(v):
            if isinstance(v, float):
                return ('%.6f' % v).rstrip('0').rstrip('.')
            if isinstance(v, (list, tuple)):
                return ', '.join(fmt(x) for x in v[:12]) + ('…' if len(v) > 12 else '')
            return str(v)

        rows = []
        rows.append(('文件', '文件名', os.path.basename(self.path)))
        rows.append(('文件', '文件大小', '%.2f MB (%d bytes)' % (self.file_size / 1048576, self.file_size)))
        rows.append(('文件', 'TIFF 字节序', 'little-endian' if self.endian == '<' else 'big-endian'))
        rows.append(('文件', 'DNG 版本', self.dng_version))
        rows.append(('文件', 'Make / Model', '%s / %s' % (self.make, self.model)))
        rows.append(('文件', 'UniqueCameraModel', self.unique_camera_model))
        rows.append(('文件', '软件版本', self.software))
        rows.append(('文件', '拍摄时间', self.datetime))
        rows.append(('文件', '相机序列号', self.camera_serial))
        rows.append(('图像', '图像尺寸', '%d × %d' % (self.width, self.height)))
        rows.append(('图像', '位深 (BitsPerSample)', fmt(self.bits_per_sample)))
        rows.append(('图像', '压缩', '%d (%s)' % (self.compression, COMPRESSION_NAMES.get(self.compression, '?'))))
        rows.append(('图像', 'PhotometricInterpretation', '%d (%s)' % (self.photometric, PHOTOMETRIC_NAMES.get(self.photometric, '?'))))
        if self.cfa_pattern:
            rows.append(('图像', 'CFA 排列', '%s  raw=%s' % (self.cfa_pattern, self.cfa_pattern_raw)))
        rows.append(('图像', 'BlackLevel', fmt(self.black_level)))
        rows.append(('图像', 'WhiteLevel', fmt(self.white_level)))
        ti = self.raw_tile_info()
        if ti.get('sof'):
            s = ti['sof']
            rows.append(('图像', 'raw 码流', '%s %d-bit, SOF 尺寸 %d×%d（两行拼一行还原为 %d×%d）' % (
                s['marker'], s['precision'], s['width'], s['height'], self.width, self.height)))
            rows.append(('图像', 'Tile 字节数', '%d bytes @ %d' % (ti['length'], ti['offset'])))
        if self.active_area:
            rows.append(('图像', 'ActiveArea', fmt(self.active_area)))
        if self.default_crop_size:
            rows.append(('图像', 'DefaultCropSize', fmt(self.default_crop_size)))
        if self.color_matrix1 is not None:
            rows.append(('色彩', 'ColorMatrix1 (%s)' % ILLUMINANT_NAMES.get(self.calibration_illuminant1, self.calibration_illuminant1),
                         fmt(self.color_matrix1.flatten().tolist())))
        if self.color_matrix2 is not None:
            rows.append(('色彩', 'ColorMatrix2 (%s)' % ILLUMINANT_NAMES.get(self.calibration_illuminant2, self.calibration_illuminant2),
                         fmt(self.color_matrix2.flatten().tolist())))
        if self.as_shot_neutral is not None:
            rows.append(('色彩', 'AsShotNeutral', fmt(self.as_shot_neutral.tolist())))
        rows.append(('色彩', 'BaselineExposure', fmt(self.baseline_exposure)))
        if self.profile_tone_curve:
            rows.append(('色彩', 'ProfileToneCurve', '%d 点（相机内置曲线）' % len(self.profile_tone_curve)))
        prevs = self.previews
        for p in prevs:
            rows.append(('预览', p['ifd_name'], '%d×%d, %s, %d bytes' % (
                p['width'], p['height'], COMPRESSION_NAMES.get(p['compression'], p['compression']), p['length'])))
        for k, v in self.exif.items():
            if k == 'ExposureTime' and isinstance(v, float) and v:
                rows.append(('拍摄', '曝光时间', '1/%.0f s' % (1 / v) if v < 1 else '%.1f s' % v))
            elif k == 'FNumber' and isinstance(v, float):
                rows.append(('拍摄', '光圈', 'f/%.2f' % v))
            elif k == 'FocalLength' and isinstance(v, float):
                rows.append(('拍摄', '焦距', '%.2f mm' % v))
            else:
                rows.append(('拍摄', k, fmt(v)))
        xmp = self.xmp
        for key in ['drone-dji:ProductName', 'drone-dji:GpsLatitude', 'drone-dji:GpsLongitude',
                    'drone-dji:AbsoluteAltitude', 'drone-dji:RelativeAltitude',
                    'drone-dji:GimbalYawDegree', 'drone-dji:GimbalPitchDegree', 'drone-dji:GimbalRollDegree',
                    'drone-dji:FlightYawDegree', 'drone-dji:FlightPitchDegree', 'drone-dji:FlightRollDegree',
                    'drone-dji:WhiteBalanceCCT', 'drone-dji:SensorTemperature',
                    'drone-dji:ShutterType', 'drone-dji:CamReverse', 'drone-dji:GimbalReverse']:
            if key in xmp:
                rows.append(('XMP', key.split(':')[1], xmp[key]))
        pi = self.private_data_info()
        if pi:
            rows.append(('私有数据', 'DNGPrivateData', '%d bytes, head=%s' % (pi['length'], pi['head_ascii'])))
        mi = self.makernote_info()
        if mi:
            rows.append(('私有数据', 'MakerNote', '%d bytes, head=%s' % (mi['length'], mi['head_hex'])))
        return rows

    # ----------------------------------------------------------------- pixels
    def read_linear(self, half_size: bool = True) -> np.ndarray:
        """Demosaiced camera-native linear RGB, uint16, white scaled to 65535."""
        if rawpy is None:
            raise RuntimeError('rawpy is not installed')
        with rawpy.imread(self.path) as raw:
            rgb = raw.postprocess(half_size=half_size,
                                  output_color=rawpy.ColorSpace.raw,
                                  output_bps=16,
                                  gamma=(1, 1),
                                  no_auto_bright=True,
                                  use_camera_wb=False,
                                  user_wb=[1.0, 1.0, 1.0, 1.0],
                                  demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD,
                                  four_color_rgb=False,
                                  user_flip=0)
        return np.ascontiguousarray(rgb)

    def read_srgb(self, half_size: bool = True, bright: float = 1.0) -> np.ndarray:
        """Demosaiced 8-bit sRGB preview (LibRaw pipeline), suitable for display."""
        if rawpy is None:
            raise RuntimeError('rawpy is not installed')
        with rawpy.imread(self.path) as raw:
            rgb = raw.postprocess(half_size=half_size,
                                  use_camera_wb=True,
                                  output_bps=8,
                                  no_auto_bright=False,
                                  demosaic_algorithm=rawpy.DemosaicAlgorithm.AHD,
                                  four_color_rgb=False,
                                  user_flip=0)
        rgb = rgb.astype(np.float32) * float(bright)
        return np.clip(rgb, 0, 255).astype(np.uint8)

    def raw_bayer(self):
        if rawpy is None:
            raise RuntimeError('rawpy is not installed')
        return rawpy.imread(self.path)



