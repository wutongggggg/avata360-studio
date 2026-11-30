# -*- coding: utf-8 -*-
"""Projection, stitching and crop rendering for dual-fisheye DNG pairs."""
from __future__ import annotations

import math
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from .model import Calibration, FisheyeModel


def equirect_directions(width: int, height: int, level_R: Optional[np.ndarray] = None,
                        lon_center: float = 0.0) -> np.ndarray:
    """Return (height*width, 3) world directions for an equirectangular image."""
    lon = lon_center + (np.arange(width, dtype=np.float64) / width - 0.5) * (2 * math.pi)
    lat = (0.5 - np.arange(height, dtype=np.float64) / height) * math.pi
    LON, LAT = np.meshgrid(lon, lat)
    d = np.stack([np.cos(LAT) * np.cos(LON),
                  np.cos(LAT) * np.sin(LON),
                  np.sin(LAT)], axis=-1).reshape(-1, 3)
    if level_R is not None:
        d = d @ level_R.T
    return d


def crop_directions(width: int, height: int, hfov_deg: float, yaw_deg: float,
                    pitch_deg: float, roll_deg: float, y0: int = 0,
                    y1: Optional[int] = None) -> np.ndarray:
    """Rectilinear crop camera rays in world coordinates, shape ((y1-y0)*W, 3)."""
    if y1 is None:
        y1 = height
    aspect = width / float(height)
    hfov = math.radians(hfov_deg)
    vfov = 2.0 * math.atan(math.tan(hfov / 2.0) / aspect)
    xs = (np.arange(width, dtype=np.float64) + 0.5) / width * 2.0 - 1.0
    ys = 1.0 - (np.arange(y0, y1, dtype=np.float64) + 0.5) / height * 2.0
    X, Y = np.meshgrid(np.tan(hfov / 2.0) * xs, np.tan(vfov / 2.0) * ys)
    yaw = math.radians(yaw_deg)
    pitch = math.radians(pitch_deg)
    roll = math.radians(roll_deg)
    forward = np.array([math.cos(pitch) * math.cos(yaw),
                        math.cos(pitch) * math.sin(yaw),
                        math.sin(pitch)], dtype=np.float64)
    right0 = np.array([-math.sin(yaw), math.cos(yaw), 0.0], dtype=np.float64)
    up0 = np.cross(forward, right0)
    up0 /= np.linalg.norm(up0)
    right = right0 * math.cos(roll) + up0 * math.sin(roll)
    up = -right0 * math.sin(roll) + up0 * math.cos(roll)
    d = (right[None, None, :] * X[..., None] +
         up[None, None, :] * Y[..., None] +
         forward[None, None, :])
    d /= np.linalg.norm(d, axis=-1, keepdims=True)
    return d.reshape(-1, 3)


def _project_lens(dirs: np.ndarray, model: FisheyeModel, B: np.ndarray,
                  theta_max_deg: float = 100.6) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    v = dirs @ B  # B.T @ d for row vectors
    uv, th = model.project(v)
    thmax = math.radians(theta_max_deg)
    valid = th < thmax
    return uv, th, valid


def _remap(image: np.ndarray, uv: np.ndarray, valid: np.ndarray, shape: Tuple[int, int]) -> np.ndarray:
    h, w = shape
    mapx = np.where(valid, uv[:, 0], -1.0).astype(np.float32).reshape(h, w)
    mapy = np.where(valid, uv[:, 1], -1.0).astype(np.float32).reshape(h, w)
    if image.dtype == np.uint8:
        out = cv2.remap(image, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                        borderValue=(0, 0, 0))
        return out.astype(np.float32)
    if image.dtype == np.uint16:
        out = cv2.remap(image, mapx, mapy, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT,
                        borderValue=(0, 0, 0))
        return out.astype(np.float32)
    out = cv2.remap(image.astype(np.float32), mapx, mapy, cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_CONSTANT, borderValue=(0, 0, 0))
    return out


def _feather_weights(th1: np.ndarray, th2: np.ndarray, valid1: np.ndarray, valid2: np.ndarray,
                     feather_deg: float):
    """Blend weights preferring the lens whose optical axis is closer."""
    fw = max(1e-3, math.radians(feather_deg))
    delta = (th2 - th1).reshape(-1)
    w1 = 1.0 / (1.0 + np.exp(-delta / fw))
    w2 = 1.0 - w1
    w1 = w1 * valid1
    w2 = w2 * valid2
    # if only one lens is valid, use it fully
    only1 = valid1 & ~valid2
    only2 = valid2 & ~valid1
    w1 = np.where(only1, 1.0, w1)
    w2 = np.where(only2, 1.0, w2)
    total = w1 + w2
    good = total > 1e-8
    w1 = np.where(good, w1 / np.maximum(total, 1e-8), 0.0)
    w2 = np.where(good, w2 / np.maximum(total, 1e-8), 0.0)
    return w1, w2, good


def stitch_equirect(images: Sequence[np.ndarray], calib: Calibration,
                    width: int = 2048, height: Optional[int] = None,
                    feather_deg: float = 3.0,
                    gains: Optional[Sequence[np.ndarray]] = None,
                    theta_max_deg: float = 100.6,
                    chunk_rows: int = 256) -> Tuple[np.ndarray, np.ndarray]:
    """Stitch two lens images into an equirectangular panorama.

    images: [down_image, up_image], same dtype and resolution.
    Returns (float32 panorama in input dtype scale, float32 coverage mask 0/1).
    """
    if height is None:
        height = width // 2
    h, w = images[0].shape[:2]
    scale = w / 7680.0
    models = [calib.down.scaled(scale), calib.up.scaled(scale)]
    Bs = [calib.B_down, calib.B_up]
    level_R = calib.world_rotation()
    out = np.zeros((height, width, 3), dtype=np.float32)
    cov = np.zeros((height, width), dtype=np.float32)
    g = gains or [np.ones(3), np.ones(3)]
    all_dirs = equirect_directions(width, height, level_R=level_R).reshape(height, width, 3)
    for y0 in range(0, height, chunk_rows):
        y1 = min(height, y0 + chunk_rows)
        dirs = all_dirs[y0:y1].reshape(-1, 3)
        vals = []
        ths = []
        valids = []
        for k in range(2):
            uv, th, valid = _project_lens(dirs, models[k], Bs[k], theta_max_deg)
            img = _remap(images[k], uv, valid, (y1 - y0, width))
            img = img * np.asarray(g[k], dtype=np.float32)[None, None, :]
            vals.append(img.reshape(-1, 3))
            ths.append(th)
            valids.append(valid)
        w1, w2, good = _feather_weights(ths[0], ths[1], valids[0], valids[1], feather_deg)
        block = (vals[0] * w1[:, None] + vals[1] * w2[:, None]).reshape(y1 - y0, width, 3)
        out[y0:y1] = block
        cov[y0:y1] = good.reshape(y1 - y0, width)
    return out, cov


def _to_uint8(img: np.ndarray) -> np.ndarray:
    return np.clip(img + 0.5, 0, 255).astype(np.uint8)


def _to_uint16(img: np.ndarray) -> np.ndarray:
    return np.clip(img + 0.5, 0, 65535).astype(np.uint16)


def render_crop(images: Sequence[np.ndarray], calib: Calibration, width: int, height: int,
                hfov_deg: float, yaw_deg: float, pitch_deg: float, roll_deg: float,
                feather_deg: float = 3.0,
                gains: Optional[Sequence[np.ndarray]] = None,
                theta_max_deg: float = 100.6,
                level_R: Optional[np.ndarray] = None) -> Tuple[np.ndarray, np.ndarray]:
    """Render a rectilinear crop directly from the two lens images.

    Returns (image in input dtype, coverage mask uint8 0/255).
    """
    h, w = images[0].shape[:2]
    scale = w / 7680.0
    models = [calib.down.scaled(scale), calib.up.scaled(scale)]
    Bs = [calib.B_down, calib.B_up]
    dirs = crop_directions(width, height, hfov_deg, yaw_deg, pitch_deg, roll_deg)
    if level_R is not None:
        dirs = dirs @ level_R
    vals = []
    ths = []
    valids = []
    g = gains or [np.ones(3), np.ones(3)]
    for k in range(2):
        uv, th, valid = _project_lens(dirs, models[k], Bs[k], theta_max_deg)
        img = _remap(images[k], uv, valid, (height, width))
        img = img * np.asarray(g[k], dtype=np.float32)[None, None, :]
        vals.append(img.reshape(-1, 3))
        ths.append(th)
        valids.append(valid)
    w1, w2, good = _feather_weights(ths[0], ths[1], valids[0], valids[1], feather_deg)
    out = vals[0] * w1[:, None] + vals[1] * w2[:, None]
    out = out.reshape(height, width, 3)
    if images[0].dtype == np.uint8:
        out = _to_uint8(out)
    elif images[0].dtype == np.uint16:
        out = _to_uint16(out)
    return out, (good.reshape(height, width) * 255).astype(np.uint8)


def render_crop_tiled(images: Sequence[np.ndarray], calib: Calibration, width: int,
                      height: int, hfov_deg: float, yaw_deg: float, pitch_deg: float,
                      roll_deg: float, feather_deg: float = 3.0,
                      gains: Optional[Sequence[np.ndarray]] = None,
                      theta_max_deg: float = 100.6, tile_rows: int = 256,
                      progress: Optional[Callable[[float], None]] = None,
                      level_R: Optional[np.ndarray] = None):
    """Memory-friendly rectilinear render used for full-resolution DNG export."""
    h, w = images[0].shape[:2]
    scale = w / 7680.0
    models = [calib.down.scaled(scale), calib.up.scaled(scale)]
    Bs = [calib.B_down, calib.B_up]
    g = gains or [np.ones(3), np.ones(3)]
    out = np.zeros((height, width, 3), dtype=np.uint16 if images[0].dtype == np.uint16 else np.uint8)
    cover = np.zeros((height, width), dtype=np.uint8)
    for y0 in range(0, height, tile_rows):
        y1 = min(height, y0 + tile_rows)
        dirs = crop_directions(width, height, hfov_deg, yaw_deg, pitch_deg, roll_deg, y0, y1)
        if level_R is not None:
            dirs = dirs @ level_R
        vals = []
        ths = []
        valids = []
        for k in range(2):
            uv, th, valid = _project_lens(dirs, models[k], Bs[k], theta_max_deg)
            img = _remap(images[k], uv, valid, (y1 - y0, width))
            img = img * np.asarray(g[k], dtype=np.float32)[None, None, :]
            vals.append(img.reshape(-1, 3))
            ths.append(th)
            valids.append(valid)
        w1, w2, good = _feather_weights(ths[0], ths[1], valids[0], valids[1], feather_deg)
        block = (vals[0] * w1[:, None] + vals[1] * w2[:, None]).reshape(y1 - y0, width, 3)
        if out.dtype == np.uint8:
            out[y0:y1] = _to_uint8(block)
        else:
            out[y0:y1] = _to_uint16(block)
        cover[y0:y1] = (good.reshape(y1 - y0, width) * 255).astype(np.uint8)
        if progress:
            progress(y1 / float(height))
    return out, cover


def lens_equirect(image: np.ndarray, model: FisheyeModel, B: np.ndarray,
                  width: int, height: int, level_R: Optional[np.ndarray] = None,
                  theta_max_deg: float = 100.6) -> Tuple[np.ndarray, np.ndarray]:
    """Render one lens into equirect, returning float32 image and valid mask."""
    h, w = image.shape[:2]
    scale = w / 7680.0
    m = model.scaled(scale)
    dirs = equirect_directions(width, height, level_R=level_R)
    uv, th, valid = _project_lens(dirs, m, B, theta_max_deg)
    img = _remap(image, uv, valid, (height, width))
    return img, (valid.reshape(height, width) * 255).astype(np.uint8)


def estimate_gains(images: Sequence[np.ndarray], calib: Calibration,
                   work_width: int = 768, work_height: int = 384,
                   sample_frac: float = 0.15) -> List[np.ndarray]:
    """Estimate per-channel gain that matches up-lens colour/exposure to down.

    Works on linear uint16 or sRGB uint8 images.  The estimate is computed on a
    downscaled equirect overlap using robust medians.
    """
    small = []
    for im in images:
        # lens images are square; work_width is the lens working size,
        # work_height is the equirect preview height
        small.append(cv2.resize(im, (work_width, work_width), interpolation=cv2.INTER_AREA))
    d1, m1 = lens_equirect(small[0], calib.down, calib.B_down, work_width, work_height,
                           calib.world_rotation())
    d2, m2 = lens_equirect(small[1], calib.up, calib.B_up, work_width, work_height,
                           calib.world_rotation())
    ov = (m1 > 0) & (m2 > 0)
    # exclude very dark and clipped pixels
    scale = 255.0 if small[0].dtype == np.uint8 else 65535.0
    lum1 = d1.mean(axis=2)
    lum2 = d2.mean(axis=2)
    ok = ov & (lum1 > 0.03 * scale) & (lum1 < 0.85 * scale) & (lum2 > 0.03 * scale) & (lum2 < 0.85 * scale)
    if ok.sum() < 100:
        ok = ov
    g = np.ones(3, dtype=np.float32)
    for c in range(3):
        a = d1[..., c][ok]
        b = d2[..., c][ok]
        ratio = a / np.maximum(b, 1e-6)
        g[c] = float(np.clip(np.median(ratio), 0.5, 2.0))
    return [np.ones(3, dtype=np.float32), g]
