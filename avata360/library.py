# -*- coding: utf-8 -*-
"""Photo library / filmstrip data model."""
from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .dng import read_preview_bytes
from .project import AvataProject, discover_pair


ASPECTS = [(16, 9), (3, 2), (4, 3), (1, 1), (2, 1), (9, 16)]


def aspect_dims(params: dict):
    idx = int(params.get('aspect_index', 0))
    if 0 <= idx < len(ASPECTS):
        return ASPECTS[idx]
    return (int(params.get('custom_w', 16)), int(params.get('custom_h', 9)))


def default_params() -> dict:
    return dict(
        hfov=90.0, yaw=110.0, pitch=-15.0, roll=0.0, feather=3.0,
        ev=None, aspect_index=0, custom_w=16, custom_h=9,
        auto_size=True, pxdeg=42.0,
    )


@dataclass
class PhotoItem:
    down_path: str
    up_path: str
    name: str
    thumb_jpeg: Optional[bytes] = None
    params: Dict = field(default_factory=default_params)
    project: Optional[AvataProject] = None
    checked: bool = True
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def key(self) -> str:
        return '%s#%s' % (os.path.normcase(os.path.abspath(self.down_path)), self.uid)

    @property
    def source_key(self) -> str:
        return os.path.normcase(os.path.abspath(self.down_path))

    @property
    def loaded(self) -> bool:
        return self.project is not None


def _name_for(down_path: str) -> str:
    stem = os.path.splitext(os.path.basename(down_path))[0]
    import re
    return re.sub(r'[_-]?(DOWN|UP)$', '', stem, flags=re.IGNORECASE)


def scan_pairs(paths: List[str]) -> List[PhotoItem]:
    """Group arbitrary DNG/folder paths into unique DOWN/UP pairs."""
    files: List[str] = []
    for p in paths:
        p = os.path.abspath(p)
        if os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                for n in names:
                    if n.lower().endswith('.dng'):
                        files.append(os.path.join(root, n))
                # keep folder scans shallow-ish but allow nested
        elif os.path.isfile(p) and p.lower().endswith('.dng'):
            files.append(p)

    pairs = []
    seen = set()
    for f in files:
        try:
            down, up = discover_pair(f)
        except Exception:
            continue
        if not down or not up:
            continue
        key = os.path.normcase(os.path.abspath(down))
        if key in seen:
            continue
        seen.add(key)
        thumb = read_preview_bytes(down, prefer_large=True) or read_preview_bytes(up, prefer_large=True)
        pairs.append(PhotoItem(down_path=os.path.abspath(down),
                               up_path=os.path.abspath(up),
                               name=_name_for(down),
                               thumb_jpeg=thumb))
    pairs.sort(key=lambda x: x.name)
    return pairs
