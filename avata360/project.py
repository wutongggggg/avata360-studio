# -*- coding: utf-8 -*-
"""High level project object tying two DNG files, calibration and rendering together."""
from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .calibrate import calibrate_pair
from .dng import DNGFile
from .model import Calibration
from .stitch import estimate_gains, render_crop, render_crop_tiled, stitch_equirect

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(os.path.dirname(PACKAGE_DIR), 'profiles')
DEFAULT_PROFILE = os.path.join(PROFILE_DIR, 'avata360_default.json')


def _safe(s: str) -> str:
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', s or 'unknown')


def tone_match_preview(img: np.ndarray, jpeg_bytes: Optional[bytes]) -> np.ndarray:
    """Brighten a rawpy preview to roughly match DJI's embedded JPEG tone curve.

    This is display-only.  Export always uses the untouched linear RAW values;
    this merely makes the on-screen preview look like the camera JPEG instead of
    a dark, linear-ish rendering.
    """
    if not jpeg_bytes:
        return img
    try:
        ref = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
        if ref is None:
            return img
        ref_gray = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY).astype(np.float32)
        img_gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY).astype(np.float32)
        p_ref = float(np.percentile(ref_gray, 50))
        p_img = float(np.percentile(img_gray, 50))
        if p_img < 1 or p_ref < 1:
            return img
        gamma = math.log(max(p_ref, 1) / 255.0) / math.log(max(p_img, 1) / 255.0)
        gamma = float(np.clip(gamma, 0.45, 1.6))
        out = (np.power(np.clip(img.astype(np.float32) / 255.0, 0, 1), gamma) * 255.0)
        # gentle contrast + saturation so the preview resembles the camera JPEG
        out = np.clip((out - 127.5) * 1.06 + 127.5, 0, 255)
        hsv = cv2.cvtColor(out.astype(np.uint8), cv2.COLOR_RGB2HSV).astype(np.float32)
        hsv[..., 1] = np.clip(hsv[..., 1] * 1.12, 0, 255)
        out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB)
        return out
    except Exception:
        return img


def discover_pair(path: str) -> Tuple[str, str]:
    """Given one DNG path, find its UP/DOWN sibling. Returns (down_path, up_path)."""
    path = os.path.abspath(path)
    folder = os.path.dirname(path)
    name = os.path.basename(path)
    low = name.lower()
    if 'down' in low:
        other = re.sub('down', 'UP', name, flags=re.IGNORECASE)
        other = other.replace('UP', 'UP')
        # try direct replacements preserving original case variants
        candidates = [name.replace('DOWN', 'UP'), name.replace('down', 'up'), name.replace('Down', 'Up')]
        for cand in candidates:
            p = os.path.join(folder, cand)
            if os.path.exists(p) and os.path.abspath(p) != path:
                return path, p
        return path, ''
    if 'up' in low:
        candidates = [name.replace('UP', 'DOWN'), name.replace('up', 'down'), name.replace('Up', 'Down')]
        for cand in candidates:
            p = os.path.join(folder, cand)
            if os.path.exists(p) and os.path.abspath(p) != path:
                return p, path
        return '', path
    # fall back: look for any DNG in folder whose name differs only by up/down
    for f in os.listdir(folder):
        if not f.lower().endswith('.dng'):
            continue
        if f == name:
            continue
        if ('up' in f.lower() and 'down' not in f.lower()):
            return path, os.path.join(folder, f)
        if ('down' in f.lower() and 'up' not in f.lower()):
            return os.path.join(folder, f), path
    return path, ''


class AvataProject:
    """A pair of DJI Avata 360 DNGs (DOWN + UP)."""

    def __init__(self, down_path: str, up_path: str):
        self.down = DNGFile(down_path)
        self.up = DNGFile(up_path)
        self.calibration: Optional[Calibration] = None
        self.display_images: Optional[List[np.ndarray]] = None
        self.preview_images: Optional[List[np.ndarray]] = None
        self.fast_images: Optional[List[np.ndarray]] = None
        self.preview_size = 1600
        self.fast_size = 960
        self.gains: Optional[List[np.ndarray]] = None
        self.panorama: Optional[np.ndarray] = None
        self.panorama_size: Optional[int] = None
        self.calibration_warning: str = ''

    @classmethod
    def open(cls, path: str) -> "AvataProject":
        down, up = discover_pair(path)
        if not down or not up:
            raise FileNotFoundError('找不到与 %s 配对的另一个镜头 DNG（文件名应包含 UP / DOWN）' % os.path.basename(path))
        return cls(down, up)

    @property
    def name(self) -> str:
        stem = os.path.splitext(os.path.basename(self.down.path))[0]
        stem = re.sub(r'[_-]?(DOWN|UP)$', '', stem, flags=re.IGNORECASE)
        return stem

    # --------------------------------------------------------------- profile
    def _cache_profile_path(self) -> str:
        key = '%s__%s' % (_safe(self.down.camera_serial), _safe(self.up.camera_serial))
        return os.path.join(PROFILE_DIR, 'cache', key + '.json')

    def load_calibration(self, allow_default: bool = True) -> Calibration:
        """Load a cached per-camera profile, else the bundled approximate profile."""
        cache = self._cache_profile_path()
        if os.path.exists(cache):
            self.calibration = Calibration.load(cache)
            self.calibration_warning = ''
            return self.calibration
        if allow_default and os.path.exists(DEFAULT_PROFILE):
            self.calibration = Calibration.load(DEFAULT_PROFILE)
            self.calibration_warning = ('当前使用内置 Avata360 通用标定（近似值）。'
                                        '建议点击“自动标定”针对本组照片优化，以消除接缝重影。')
            return self.calibration
        raise FileNotFoundError('没有可用的标定文件，请先执行自动标定')

    def calibrate(self, progress: Optional[Callable[[str, float], None]] = None) -> Calibration:
        cal = calibrate_pair(self.down, self.up, work=1920, progress=progress)
        cache = self._cache_profile_path()
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        cal.save(cache)
        self.calibration = cal
        self.calibration_warning = ''
        # force the display pipeline to recompute gains / panorama with the new model
        self.display_images = None
        self.preview_images = None
        self.fast_images = None
        self.gains = None
        self.panorama = None
        return cal

    # --------------------------------------------------------------- display
    def load_display(self, progress: Optional[Callable[[str, float], None]] = None) -> List[np.ndarray]:
        if self.display_images is not None:
            return self.display_images
        if progress:
            progress('读取 DOWN 预览…', 0.1)
        im1 = tone_match_preview(self.down.read_srgb(half_size=True), self.down.preview_jpeg('large'))
        if progress:
            progress('读取 UP 预览…', 0.55)
        im2 = tone_match_preview(self.up.read_srgb(half_size=True), self.up.preview_jpeg('large'))
        self.display_images = [im1, im2]
        self.preview_images = [cv2.resize(im1, (self.preview_size, self.preview_size), interpolation=cv2.INTER_AREA),
                               cv2.resize(im2, (self.preview_size, self.preview_size), interpolation=cv2.INTER_AREA)]
        self.fast_images = [cv2.resize(im1, (self.fast_size, self.fast_size), interpolation=cv2.INTER_AREA),
                            cv2.resize(im2, (self.fast_size, self.fast_size), interpolation=cv2.INTER_AREA)]
        if progress:
            progress('计算双镜头色彩/曝光匹配…', 0.75)
        if self.calibration is None:
            self.load_calibration()
        self.gains = estimate_gains(self.display_images, self.calibration)
        if progress:
            progress('完成', 1.0)
        return self.display_images

    def get_panorama(self, width: int = 2048,
                     progress: Optional[Callable[[str, float], None]] = None) -> np.ndarray:
        if self.panorama is not None and self.panorama_size == width:
            return self.panorama
        imgs = self.load_display(progress)
        if progress:
            progress('渲染全景预览…', 0.85)
        pano, _ = stitch_equirect(imgs, self.calibration, width=width, height=width // 2,
                                  feather_deg=3.0, gains=self.gains)
        self.panorama = np.clip(pano, 0, 255).astype(np.uint8)
        self.panorama_size = width
        if progress:
            progress('完成', 1.0)
        return self.panorama

    def render_preview_crop(self, width: int, height: int, hfov: float, yaw: float,
                            pitch: float, roll: float, feather: float = 3.0,
                            bright: float = 1.0, fast: bool = False) -> Tuple[np.ndarray, np.ndarray]:
        if fast and self.fast_images is not None:
            imgs = self.fast_images
        elif self.preview_images is not None:
            imgs = self.preview_images
        else:
            imgs = self.load_display()
        if bright != 1.0:
            imgs = [np.clip(im.astype(np.float32) * bright, 0, 255).astype(np.uint8) for im in imgs]
        return render_crop(imgs, self.calibration, width, height, hfov, yaw, pitch, roll,
                           feather_deg=feather, gains=self.gains,
                           level_R=self.calibration.world_rotation())

    # ---------------------------------------------------------------- export
    def export_dng(self, out_path: str, width: int, height: int, hfov: float,
                   yaw: float, pitch: float, roll: float, feather: float = 3.0,
                   progress: Optional[Callable[[str, float], None]] = None,
                   embed_preview: bool = True, bayer_compat: bool = False) -> str:
        from .dngwriter import write_bayer_dng, write_linear_dng

        if self.calibration is None:
            self.load_calibration()
        if progress:
            progress('读取 DOWN 全分辨率 RAW…', 0.02)
        down_lin = self.down.read_linear(half_size=False)
        if progress:
            progress('读取 UP 全分辨率 RAW…', 0.15)
        up_lin = self.up.read_linear(half_size=False)
        if progress:
            progress('计算全分辨率色彩匹配…', 0.28)
        # downscale for gain estimation (linear uint16)
        small = [cv2.resize(down_lin, (960, 960), interpolation=cv2.INTER_AREA),
                 cv2.resize(up_lin, (960, 960), interpolation=cv2.INTER_AREA)]
        gains = estimate_gains(small, self.calibration, work_width=768, work_height=384)
        if progress:
            progress('渲染 %.0f×%.0f 裁切区域…' % (width, height), 0.34)
        rgb, cover = render_crop_tiled([down_lin, up_lin], self.calibration, width, height,
                                       hfov, yaw, pitch, roll, feather_deg=feather,
                                       gains=gains, tile_rows=256,
                                       level_R=self.calibration.world_rotation(),
                                       progress=lambda f: progress('渲染裁切区域… %.0f%%' % (f * 100), 0.34 + 0.46 * f) if progress else None)
        if progress:
            progress('生成预览图…', 0.82)
        preview_jpeg = None
        if embed_preview:
            try:
                imgs = self.display_images or self.load_display()
                pw = min(1600, width)
                ph = max(1, int(round(pw * height / float(width))))
                prev, _ = render_crop(imgs, self.calibration, pw, ph, hfov, yaw, pitch, roll,
                                      feather_deg=feather, gains=self.gains,
                                      level_R=self.calibration.world_rotation())
                ok, buf = cv2.imencode('.jpg', cv2.cvtColor(prev, cv2.COLOR_RGB2BGR),
                                       [cv2.IMWRITE_JPEG_QUALITY, 92])
                if ok:
                    preview_jpeg = buf.tobytes()
            except Exception:
                preview_jpeg = None
        meta = self._export_metadata(width, height)
        if bayer_compat:
            # Re-mosaic rendered RGB into a single-channel CFA DNG.  This is
            # for RAW denoisers that refuse LinearRaw DNGs (e.g. Lightroom AI
            # Denoise); it is optional and disabled by default.
            mosaic = np.zeros((height, width), dtype=np.uint16)
            mosaic[0::2, 0::2] = rgb[0::2, 0::2, 0]
            mosaic[0::2, 1::2] = rgb[0::2, 1::2, 1]
            mosaic[1::2, 0::2] = rgb[1::2, 0::2, 1]
            mosaic[1::2, 1::2] = rgb[1::2, 1::2, 2]
            if progress:
                progress('封装 Bayer DNG（兼容 LR AI 去杂色）…', 0.9)
            write_bayer_dng(out_path, mosaic, meta)
        else:
            if progress:
                progress('封装 DNG（16-bit LinearRaw）…', 0.9)
            write_linear_dng(out_path, rgb, meta, preview_jpeg=preview_jpeg)
        if progress:
            progress('完成：%s' % os.path.basename(out_path), 1.0)
        return out_path

    def export_panorama_dng(self, out_path: str, width: int = 7680,
                            progress: Optional[Callable[[str, float], None]] = None,
                            embed_preview: bool = True) -> str:
        """Export the whole stitched sphere as a 2:1 LinearRaw DNG."""
        from .dngwriter import write_bayer_dng, write_linear_dng
        from .stitch import stitch_equirect

        width = int(width)
        if width % 2:
            width += 1
        height = width // 2
        if self.calibration is None:
            self.load_calibration()
        if progress:
            progress('读取 DOWN 全分辨率 RAW…', 0.02)
        down_lin = self.down.read_linear(half_size=False)
        if progress:
            progress('读取 UP 全分辨率 RAW…', 0.15)
        up_lin = self.up.read_linear(half_size=False)
        if progress:
            progress('计算全分辨率色彩匹配…', 0.28)
        small = [cv2.resize(down_lin, (960, 960), interpolation=cv2.INTER_AREA),
                 cv2.resize(up_lin, (960, 960), interpolation=cv2.INTER_AREA)]
        gains = estimate_gains(small, self.calibration, work_width=768, work_height=384)
        if progress:
            progress('拼接 %.0f×%.0f 全景…' % (width, height), 0.34)
        pano, cover = stitch_equirect([down_lin, up_lin], self.calibration, width, height,
                                      feather_deg=3.0, gains=gains, chunk_rows=256)
        if progress:
            progress('编码 16-bit 全景数据…', 0.78)
        rgb = np.clip(pano + 0.5, 0, 65535).astype(np.uint16)
        preview_jpeg = None
        if embed_preview:
            try:
                disp = self.display_images or self.load_display()
                pano8, _ = stitch_equirect(disp, self.calibration, min(2048, width),
                                           min(1024, width // 2), 3.0, self.gains)
                pano8 = np.clip(pano8, 0, 255).astype(np.uint8)
                ok, buf = cv2.imencode('.jpg', cv2.cvtColor(pano8, cv2.COLOR_RGB2BGR),
                                       [cv2.IMWRITE_JPEG_QUALITY, 92])
                if ok:
                    preview_jpeg = buf.tobytes()
            except Exception:
                preview_jpeg = None
        if progress:
            progress('封装 DNG（16-bit LinearRaw）…', 0.9)
        write_linear_dng(out_path, rgb, self._export_metadata(width, height),
                         preview_jpeg=preview_jpeg)
        if progress:
            progress('完成：%s' % os.path.basename(out_path), 1.0)
        return out_path

    def _export_metadata(self, width: int, height: int) -> dict:
        d = self.down
        xmp = d.xmp
        return dict(
            make=d.make or 'DJI',
            model=d.model or 'FCA188',
            unique_camera_model=d.unique_camera_model or 'DJI FCA188',
            software='Avata360 Studio %s' % __import__('avata360').__version__,
            datetime=d.datetime or time.strftime('%Y:%m:%d %H:%M:%S'),
            orientation=1,
            color_matrix1=d.color_matrix1.tolist() if d.color_matrix1 is not None else None,
            color_matrix2=d.color_matrix2.tolist() if d.color_matrix2 is not None else None,
            as_shot_neutral=d.as_shot_neutral.tolist() if d.as_shot_neutral is not None else [1, 1, 1],
            calibration_illuminant1=d.calibration_illuminant1,
            calibration_illuminant2=d.calibration_illuminant2,
            baseline_exposure=d.baseline_exposure,
            profile_tone_curve=d.profile_tone_curve,
            cfa_pattern=[0, 1, 1, 2],
            camera_serial=d.camera_serial,
            source_filename=os.path.basename(d.path),
            xmp=d.xmp_text,
            crop_info=dict(width=width, height=height),
        )





