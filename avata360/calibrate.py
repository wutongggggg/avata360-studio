# -*- coding: utf-8 -*-
"""Automatic dual-lens calibration from SIFT correspondences in the overlap ring."""
from __future__ import annotations

import json
import os
import time
from typing import Callable, Optional, Tuple

import cv2
import numpy as np
from scipy.optimize import least_squares

from .dng import DNGFile
from .model import Calibration, FisheyeModel

_DEFAULT_CAL_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 'profiles', 'avata360_default.json')


def _default_shape():
    """Return (f, a, b) of the bundled Avata360 profile at full 7680 scale."""
    try:
        cal = Calibration.load(_DEFAULT_CAL_PATH)
        return cal.down.f, cal.down.a, cal.down.b
    except Exception:
        return 2424.94, 97.96, -26.88


def _gray_for_matching(dng: DNGFile, work: int) -> np.ndarray:
    img = dng.read_srgb(half_size=True)
    img = cv2.resize(img, (work, work), interpolation=cv2.INTER_AREA)
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(g)


def _kabsch(v1: np.ndarray, v2: np.ndarray) -> np.ndarray:
    H = v1.T @ v2
    U, S, Vt = np.linalg.svd(H)
    R = Vt.T @ U.T
    if np.linalg.det(R) < 0:
        Vt[-1] *= -1
        R = Vt.T @ U.T
    return R


def _unproject(pts, f, cx, cy, a, b):
    return FisheyeModel(cx, cy, f, a, b).unproject(pts)


def _project(rays, f, cx, cy, a, b):
    return FisheyeModel(cx, cy, f, a, b).project(rays)[0]


def calibrate_pair(down: DNGFile, up: DNGFile, work: int = 1920,
                   progress: Optional[Callable[[str, float], None]] = None,
                   fit_distortion: bool = False) -> Calibration:
    """Run SIFT + joint fisheye fit. Returns a Calibration at full 7680 scale.

    By default the *shape* of the radial curve (a/f and b/f) is taken from the
    bundled Avata360 profile and only per-unit scale (f), centre (cx,cy) and
    relative rotation are fitted.  This keeps the extrapolation to the poles
    stable.  Set fit_distortion=True to also fit the shared a,b terms.
    """
    t0 = time.time()

    def report(msg, frac):
        if progress:
            progress(msg, frac)

    report('读取预览…', 0.02)
    g1 = _gray_for_matching(down, work)
    g2 = _gray_for_matching(up, work)
    report('提取 SIFT 特征…', 0.15)
    sift = cv2.SIFT_create(nfeatures=20000, contrastThreshold=0.0025, edgeThreshold=12)
    k1, d1 = sift.detectAndCompute(g1, None)
    k2, d2 = sift.detectAndCompute(g2, None)
    if d1 is None or d2 is None:
        raise RuntimeError('SIFT 未找到足够特征')
    bf = cv2.BFMatcher()
    mm = bf.knnMatch(d1, d2, k=2)
    good = [m for m, n in mm if m.distance < 0.78 * n.distance]
    if len(good) < 40:
        raise RuntimeError('上下镜头重叠区域匹配点过少（%d 个），无法自动标定' % len(good))
    P = np.float32([k1[m.queryIdx].pt for m in good])
    Q = np.float32([k2[m.trainIdx].pt for m in good])
    report('估算相对旋转…', 0.45)

    f_full, a_full, b_full = _default_shape()
    scale = work / 7680.0
    f_prior = f_full * scale
    a_prior = a_full * scale
    b_prior = b_full * scale
    cam1 = (f_prior, work / 2.0, work / 2.0, a_prior, b_prior)
    cam2 = (f_prior, work / 2.0, work / 2.0, a_prior, b_prior)
    v1 = _unproject(P, cam1[0], cam1[1], cam1[2], a_prior, b_prior)
    v2 = _unproject(Q, cam2[0], cam2[1], cam2[2], a_prior, b_prior)
    keep = np.ones(len(P), bool)
    R = np.eye(3)
    for _ in range(8):
        R = _kabsch(v1[keep], v2[keep])
        vp = v1 @ R.T
        ang = np.degrees(np.arccos(np.clip(np.sum(vp * v2, axis=1), -1, 1)))
        keep = ang < max(1.0, np.median(ang) * 3.0)
    if keep.sum() < 30:
        raise RuntimeError('相对旋转估计失败（内点 %d）' % keep.sum())
    rv0, _ = cv2.Rodrigues(R)

    report('联合优化镜头参数…', 0.6)

    def make_residual(fixed_a, fixed_b, fine):
        def residual(x):
            cx1, cy1, f1, cx2, cy2, f2 = x[0:6]
            rv = x[6:9]
            if fine:
                a, b = x[9], x[10]
            else:
                a, b = fixed_a, fixed_b
            Rm = cv2.Rodrigues(rv.reshape(3, 1))[0]
            vv1 = _unproject(P[keep], f1, cx1, cy1, a, b)
            vv2 = _unproject(Q[keep], f2, cx2, cy2, a, b)
            p1 = _project(vv1 @ Rm.T, f2, cx2, cy2, a, b)
            p2 = _project(vv2 @ Rm, f1, cx1, cy1, a, b)
            err = np.concatenate([(p1 - Q[keep]).ravel(), (p2 - P[keep]).ravel()])
            if fine:
                # weak priors keep the lens curve from wandering too far
                prior = np.array([
                    1.0 * (f1 - f_prior) / max(50.0, f_prior),
                    1.0 * (f2 - f_prior) / max(50.0, f_prior),
                    0.5 * (a - a_prior) / max(20.0, abs(a_prior)),
                    0.5 * (b - b_prior) / max(5.0, abs(b_prior)),
                ]) * 3.0
                err = np.concatenate([err, prior])
            return err
        return residual

    x0 = np.array([cam1[1], cam1[2], cam1[0], cam2[1], cam2[2], cam2[0], *rv0.ravel()])
    x_scale = [10, 10, 10, 10, 10, 10, .01, .01, .01]
    if fit_distortion:
        x0 = np.concatenate([x0, [a_prior, b_prior]])
        x_scale += [1.0, 1.0]
    residual = make_residual(a_prior, b_prior, fit_distortion)
    sol = least_squares(residual, x0, loss='soft_l1', f_scale=1.5, max_nfev=600, x_scale=x_scale)
    x = sol.x
    e = residual(x).reshape(2, -1).T
    e = np.linalg.norm(e, axis=1)
    p50, p90 = float(np.percentile(e, 50)), float(np.percentile(e, 90))
    if not np.all(np.isfinite(x)) or p50 > 5.0:
        raise RuntimeError('镜头参数优化失败（残差 %.2f px）' % p50)

    report('生成标定文件…', 0.9)
    factor = 1.0 / scale
    R = cv2.Rodrigues(x[6:9].reshape(3, 1))[0]
    a_out = a_prior * factor if not fit_distortion else x[9] * factor
    b_out = b_prior * factor if not fit_distortion else x[10] * factor
    cal = Calibration(
        down=FisheyeModel(x[0] * factor, x[1] * factor, x[2] * factor, a_out, b_out,
                          image_width=7680, image_height=7680),
        up=FisheyeModel(x[3] * factor, x[4] * factor, x[5] * factor, a_out, b_out,
                        image_width=7680, image_height=7680),
        R_down_to_up=R,
        source='auto',
        residual_px_p50=p50,
        residual_px_p90=p90,
        match_count=int(keep.sum()),
    )
    report('完成（%.1f 秒，%d 匹配点，残差 %.2f px）' % (time.time() - t0, int(keep.sum()), p50), 1.0)
    return cal
