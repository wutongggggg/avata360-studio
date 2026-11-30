# -*- coding: utf-8 -*-
"""Command line interface for Avata360 Studio."""
from __future__ import annotations

import argparse
import os
import sys

import cv2
import numpy as np

from .dng import DNGFile
from .project import AvataProject
from .utils import imwrite_unicode


def cmd_inspect(args):
    d = DNGFile(args.dng)
    print('=' * 70)
    print(os.path.basename(d.path))
    print('=' * 70)
    section = None
    for s, k, v in d.summary_rows():
        if s != section:
            print('\n[%s]' % s)
            section = s
        print('  %-28s %s' % (k, v))


def cmd_calibrate(args):
    p = AvataProject.open(args.dng)
    cal = p.calibrate(lambda m, f: print('[%3d%%] %s' % (f * 100, m)))
    print('标定完成：%s' % p._cache_profile_path())
    print('残差 p50=%.2f px, p90=%.2f px, 匹配点=%d' % (
        cal.residual_px_p50, cal.residual_px_p90, cal.match_count))


def cmd_stitch(args):
    p = AvataProject.open(args.dng)
    p.load_calibration()
    p.load_display()
    pano = p.get_panorama(args.width)
    if args.bright:
        pano = np.clip(pano.astype(np.float32) * args.bright, 0, 255).astype(np.uint8)
    imwrite_unicode(args.out, cv2.cvtColor(pano, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 95])
    print('已写出全景：%s (%dx%d)' % (args.out, pano.shape[1], pano.shape[0]))


def cmd_export(args):
    p = AvataProject.open(args.dng)
    p.load_calibration()
    w = args.width
    h = args.height or int(round(w * 9 / 16.0))
    p.export_dng(args.out, w, h, args.fov, args.yaw, args.pitch, args.roll,
                 feather=args.feather,
                 progress=lambda m, f: print('[%3d%%] %s' % (f * 100, m)))
    print('已写出 RAW DNG：%s' % args.out)


def cmd_export_pano(args):
    p = AvataProject.open(args.dng)
    p.load_calibration()
    p.export_panorama_dng(args.out, args.width,
                          progress=lambda m, f: print('[%3d%%] %s' % (f * 100, m)))
    print('已写出全景 RAW DNG：%s' % args.out)


def main(argv=None):
    ap = argparse.ArgumentParser(description='Avata360 Studio CLI')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p = sub.add_parser('inspect', help='显示 DNG 封装/元数据')
    p.add_argument('dng')
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser('calibrate', help='自动标定一对 UP/DOWN DNG')
    p.add_argument('dng')
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser('stitch', help='导出全景预览 JPG')
    p.add_argument('dng')
    p.add_argument('--out', required=True)
    p.add_argument('--width', type=int, default=4096)
    p.add_argument('--bright', type=float, default=1.0)
    p.set_defaults(func=cmd_stitch)

    p = sub.add_parser('export-pano', help='导出完整 2:1 全景 RAW DNG')
    p.add_argument('dng')
    p.add_argument('--out', required=True)
    p.add_argument('--width', type=int, default=7680)
    p.set_defaults(func=cmd_export_pano)

    p = sub.add_parser('export', help='导出裁切 RAW DNG')
    p.add_argument('dng')
    p.add_argument('--out', required=True)
    p.add_argument('--width', type=int, default=4096)
    p.add_argument('--height', type=int, default=0)
    p.add_argument('--fov', type=float, default=90.0)
    p.add_argument('--yaw', type=float, default=110.0)
    p.add_argument('--pitch', type=float, default=-15.0)
    p.add_argument('--roll', type=float, default=0.0)
    p.add_argument('--feather', type=float, default=3.0)
    p.set_defaults(func=cmd_export)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == '__main__':
    main()

