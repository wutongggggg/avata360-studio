# AGENTS.md

This project is **Avata360 Studio**, a Windows desktop tool for DJI Avata 360 dual-fisheye RAW DNG stitching and LinearRaw DNG export.

Before modifying code, read [`AI_README.md`](AI_README.md) in full. It documents architecture, data contracts, invariants and known pitfalls.

Short version:

- `avata360/dng.py` reads DNG; `avata360/dngwriter.py` writes LinearRaw DNG.
- Never replace real 16-bit RAW export with JPEG or 8-bit data.
- `DNGFile.read_linear()` must keep `user_wb=[1,1,1,1]`.
- Exported DNG must be `PhotometricInterpretation=34892` (LinearRaw), 16-bit, 3-channel.
- Run `python -m pytest tests -q` after changes.
- Do not commit real DNGs, GPS, camera serials, `profiles/cache/`, or screenshots of personal photos.
