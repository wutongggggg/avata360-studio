# -*- coding: utf-8 -*-
"""Small cross-platform helpers."""
from __future__ import annotations

import os

import cv2
import numpy as np


def imwrite_unicode(path: str, image: np.ndarray, params=None) -> None:
    """cv2.imwrite replacement that works with non-ASCII (e.g. Chinese) paths."""
    ext = os.path.splitext(path)[1]
    if not ext:
        ext = '.png'
    ok, buf = cv2.imencode(ext, image, params or [])
    if not ok:
        raise IOError('无法编码图片：%s' % path)
    with open(path, 'wb') as f:
        f.write(buf.tobytes())


def imread_unicode(path: str, flags=cv2.IMREAD_COLOR):
    """cv2.imread replacement that works with non-ASCII paths."""
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, flags)
