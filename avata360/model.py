# -*- coding: utf-8 -*-
"""Fisheye projection models and dual-lens calibration for DJI Avata 360 DNG pairs."""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

import numpy as np

# World frame used throughout:
#   X = east / panorama longitude 0, Y = north / longitude +90deg, Z = up.
# The DOWN lens defines the reference. Its optical axis points to world -Z.
B_DOWN = np.array([[1.0, 0.0, 0.0],
                   [0.0, -1.0, 0.0],
                   [0.0, 0.0, -1.0]], dtype=np.float64)


@dataclass
class FisheyeModel:
    """Equisolid fisheye with a small polynomial radial correction.

    r(theta) = 2*f*sin(theta/2) + a*theta^3 + b*theta^5      (pixels)

    `f` is the equisolid focal length. With a=b=0 this is the classic
    equal-area fisheye model. The a/b terms absorb the residual measured
    against a real lens while keeping the curve smooth at theta=0 and
    well behaved beyond the fitted overlap ring.
    """
    cx: float
    cy: float
    f: float
    a: float = 0.0
    b: float = 0.0
    image_width: Optional[int] = None
    image_height: Optional[int] = None

    def r_of_theta(self, theta):
        theta = np.asarray(theta, dtype=np.float64)
        return 2.0 * self.f * np.sin(theta / 2.0) + self.a * theta ** 3 + self.b * theta ** 5

    def theta_of_r(self, r):
        r = np.asarray(r, dtype=np.float64)
        # equisolid closed-form start
        th = 2.0 * np.arcsin(np.clip(r / (2.0 * self.f), 0.0, 1.0))
        for _ in range(20):
            fv = self.r_of_theta(th) - r
            df = self.f * np.cos(th / 2.0) + 3.0 * self.a * th ** 2 + 5.0 * self.b * th ** 4
            step = fv / np.maximum(df, 1e-9)
            th = np.clip(th - step, 0.0, math.pi * 0.999)
            if np.max(np.abs(step)) < 1e-10:
                break
        return th

    def unproject(self, pts: np.ndarray) -> np.ndarray:
        """Pixel coordinates (N,2) -> unit rays (N,3) in camera coordinates."""
        pts = np.asarray(pts, dtype=np.float64)
        x = pts[:, 0] - self.cx
        y = pts[:, 1] - self.cy
        r = np.hypot(x, y)
        th = self.theta_of_r(r)
        s = np.sin(th)
        v = np.stack([s * x / np.maximum(r, 1e-12),
                      s * y / np.maximum(r, 1e-12),
                      np.cos(th)], axis=1)
        return v / np.linalg.norm(v, axis=1, keepdims=True)

    def project(self, rays: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        """Unit rays (N,3) in camera coords -> (u,v), theta arrays."""
        rays = np.asarray(rays, dtype=np.float64)
        z = np.clip(rays[:, 2], -1.0, 1.0)
        th = np.arccos(z)
        r = self.r_of_theta(th)
        s = np.sin(th)
        x = np.where(s > 1e-12, rays[:, 0] / np.maximum(s, 1e-12) * r, 0.0)
        y = np.where(s > 1e-12, rays[:, 1] / np.maximum(s, 1e-12) * r, 0.0)
        return np.stack([self.cx + x, self.cy + y], axis=1), th

    def scaled(self, factor: float) -> "FisheyeModel":
        """Return parameters scaled for an image that is `factor` times larger."""
        return FisheyeModel(self.cx * factor, self.cy * factor, self.f * factor,
                            self.a * factor, self.b * factor,
                            int(self.image_width * factor) if self.image_width else None,
                            int(self.image_height * factor) if self.image_height else None)

    def to_dict(self) -> Dict:
        return dict(cx=self.cx, cy=self.cy, f=self.f, a=self.a, b=self.b,
                    image_width=self.image_width, image_height=self.image_height)

    @classmethod
    def from_dict(cls, d: Dict) -> "FisheyeModel":
        return cls(cx=float(d['cx']), cy=float(d['cy']), f=float(d['f']),
                   a=float(d.get('a', 0.0)), b=float(d.get('b', 0.0)),
                   image_width=d.get('image_width'), image_height=d.get('image_height'))


@dataclass
class Calibration:
    down: FisheyeModel
    up: FisheyeModel
    R_down_to_up: np.ndarray
    source: str = 'auto'
    residual_px_p50: float = 0.0
    residual_px_p90: float = 0.0
    match_count: int = 0
    # extra world rotation applied to level the panorama (pitch/roll, degrees)
    level_pitch_deg: float = 0.0
    level_roll_deg: float = 0.0

    @property
    def B_down(self) -> np.ndarray:
        return B_DOWN

    @property
    def B_up(self) -> np.ndarray:
        return B_DOWN @ self.R_down_to_up.T

    def world_rotation(self) -> np.ndarray:
        """Rotation applied to world directions to level pitch/roll."""
        p = math.radians(self.level_pitch_deg)
        r = math.radians(self.level_roll_deg)
        ry = np.array([[math.cos(p), 0, math.sin(p)], [0, 1, 0], [-math.sin(p), 0, math.cos(p)]])
        rx = np.array([[1, 0, 0], [0, math.cos(r), -math.sin(r)], [0, math.sin(r), math.cos(r)]])
        return rx @ ry

    def to_dict(self) -> Dict:
        return {
            'format': 'avata360-calib-v1',
            'source': self.source,
            'down': self.down.to_dict(),
            'up': self.up.to_dict(),
            'R_down_to_up': self.R_down_to_up.tolist(),
            'residual_px_p50': self.residual_px_p50,
            'residual_px_p90': self.residual_px_p90,
            'match_count': self.match_count,
            'level_pitch_deg': self.level_pitch_deg,
            'level_roll_deg': self.level_roll_deg,
        }

    def save(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(self.to_dict(), f, indent=2, ensure_ascii=False)

    @classmethod
    def from_dict(cls, d: Dict) -> "Calibration":
        return cls(
            down=FisheyeModel.from_dict(d['down']),
            up=FisheyeModel.from_dict(d['up']),
            R_down_to_up=np.array(d['R_down_to_up'], dtype=np.float64),
            source=d.get('source', 'file'),
            residual_px_p50=float(d.get('residual_px_p50', 0.0)),
            residual_px_p90=float(d.get('residual_px_p90', 0.0)),
            match_count=int(d.get('match_count', 0)),
            level_pitch_deg=float(d.get('level_pitch_deg', 0.0)),
            level_roll_deg=float(d.get('level_roll_deg', 0.0)),
        )

    @classmethod
    def load(cls, path: str) -> "Calibration":
        with open(path, 'r', encoding='utf-8') as f:
            return cls.from_dict(json.load(f))
