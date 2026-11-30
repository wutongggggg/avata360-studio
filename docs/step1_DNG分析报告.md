# 第一步：DJI Avata 360 全景 RAW DNG 封装分析

样本：

- `sample_DOWN.DNG` — 72,485,376 B（69.13 MB）
- `sample_UP.DNG` — 76,924,416 B（73.36 MB）

结论：两个文件都是 **TIFF/DNG 1.4 外壳**，每个文件保存**一个镜头**的 7680×7680
单通道 CFA RAW；两个文件分别对应 Avata 360 的 DOWN / UP 两个鱼眼镜头，不是拼接后的
全景图。相机内没有把两镜头拼好的 DNG 直接给用户，这是 DJI Studio 无法直接导入的
根本原因之一。

---

## 1. 顶层 TIFF 结构

| 项目 | DOWN | UP |
|---|---|---:|
| 字节序 | little-endian (`II`) | little-endian (`II`) |
| First IFD offset | 8 | 8 |
| IFD0 条目数 | 46 | 46 |
| SubIFD0 条目数 | 28 | 28 |
| SubIFD1 条目数 | 15 | 15 |
| `Make` / `Model` | DJI / FCA188 | DJI / FCA188 |
| `UniqueCameraModel` | `DJI FCA188` | `DJI FCA188` |
| `Software` | `10.00.06.90` | `10.00.06.90` |
| `DNGVersion` / `DNGBackwardVersion` | 1.4.0.0 / 1.3.0.0 | 1.4.0.0 / 1.3.0.0 |
| `CameraSerialNumber` | `SN-DOWN-REDACTED` | `SN-UP-REDACTED` |
| 拍摄时间 | 2026-06-14 17:18:07 | 同一时刻 |

### IFD0（缩略图）

- 160×160，3×8-bit，Compression=7（JPEG），PhotometricInterpretation=6（YCbCr）。
- StripByteCounts：DOWN 9,728 B / UP 7,680 B。

### SubIFD0（真正的 raw 主图）

| 标签 | DOWN | UP |
|---|---|---|
| `NewSubfileType` | 0 | 0 |
| `ImageWidth` × `ImageLength` | **7680 × 7680** | **7680 × 7680** |
| `BitsPerSample` | **16** | **16** |
| `Compression` | **7（Lossless JPEG）** | **7（Lossless JPEG）** |
| `PhotometricInterpretation` | **32803（CFA/Bayer）** | **32803（CFA/Bayer）** |
| `SamplesPerPixel` | 1 | 1 |
| `PlanarConfiguration` | 1 | 1 |
| `TileWidth` × `TileLength` | 7680 × 7680 | 7680 × 7680 |
| `TileByteCounts` | 71,226,368 B | 75,978,752 B |
| `CFARepeatPatternDim` | (2,2) | (2,2) |
| `CFAPattern` | **(1,2,0,1) = GBRG** | **(1,0,2,1) = GRBG** |
| `CFAPlaneColor` | (0,1,2) = R,G,B | (0,1,2) = R,G,B |
| `BlackLevelRepeatDim` | (2,2) | (2,2) |
| `BlackLevel` | 4×4096.0 | 4×4096.0 |
| `WhiteLevel` | 62,400 | 62,400 |
| `DefaultCropOrigin` / `DefaultCropSize` | (0,0) / 7680×7680 | 同左 |
| `ActiveArea` | (0,0,7680,7680) | 同左 |

`CFAPattern` 中的 0/1/2 是 DNG 的 color plane 索引（0=R、1=G、2=B）；因此：

- DOWN 2×2 单元 = `G B / R G`（GBRG）
- UP 2×2 单元 = `G R / B G`（GRBG）

两个镜头传感器安装方向相差约 180°，所以 CFA 排列相反；去马赛克时必须分别使用
`COLOR_BayerGBRG` / `COLOR_BayerGRBG`（rawpy 会按 DNG 标签自动处理）。

### SubIFD1（大预览）

- 960×960，3×8-bit，JPEG，PhotometricInterpretation=6。
- DOWN 1,031,168 B / UP 719,872 B。
- 可用于快速预览/色调参考，但不是 raw 数据。

---

## 2. 色深与动态范围

| 指标 | 数值 | 说明 |
|---|---:|---|
| 容器位深 | **16 bit unsigned** | `BitsPerSample=16`，每个像素 2 字节 |
| Lossless JPEG 精度 | **16 bit** | SOF3 的 precision 字段 = 0x10 |
| 黑电平 | 4096 | 4 个 CFA 相位均为 4096 |
| 白电平 | 62,400 | 饱和点（不是 65535） |
| 有效线性码值范围 | 58,304 | `62400 − 4096`，约 15.8 bit 的码值跨度 |
| 压缩 | Lossless JPEG（SOF3） | 无损，不是 8-bit JPEG；解压后仍是 16-bit |

> 说明：WhiteLevel=62400 而不是 65535，说明传感器/ISP 只使用 16-bit 容器中的一部分
> 码值；这不代表“14-bit 或 12-bit”，实际可按 16-bit 线性数据处理。raw 中也能看到
> 低于黑电平的噪声值（如 3856）和高于白电平的饱和值（65535），属正常现象。

---

## 3. raw 码流的特殊封装（重点）

SubIFD0 的 tile 数据开头：

```
FF D8 FF C3 00 0B 10 0F 00 3C 00 01 00 11 00 ...
SOI  SOF3 len=11 precision=16 height=0x0F00(3840) width=0x3C00(15360) components=1
```

即：

- **Compression=7** 在 CFA 图像下表示 **Lossless JPEG**，标记为 **SOF3**，16-bit、
  单分量（无 MCU 色度子采样）。
- SOF3 中的尺寸是 **15360 × 3840**，不是 TIFF 标签声明的 7680×7680。
- 像素总数 15360×3840 = 7680×7680 = 58,982,400，恰好等于 TIFF tile 的像素数。
- 这是 DJI 的“行对打包”：存储时每行是两条传感器行首尾相接。正确还原方式：

```python
import imagecodecs
import numpy as np

tile_bytes = ...  # SubIFD0 Tag 324/325 指向的压缩数据
planar = imagecodecs.ljpeg_decode(tile_bytes)       # (3840, 15360), uint16
raw = planar.reshape(3840, 2, 7680).reshape(7680, 7680)
```

我们用 960×960 内嵌 JPEG 预览验证过该还原顺序：`raw[::8, ::8]` 去黑电平、Gamma 后
与预览灰度的相关系数为 **0.956（UP）/ 0.828（DOWN）**；转置、水平翻转、垂直翻转的
相关系数都明显更低。因此“第 2i 行在前、第 2i+1 行在后”的重组顺序正确。

> 工程含义：普通 TIFF 读取库按 `TileWidth=7680 / TileLength=7680` 读取这个 JPEG 时
> 会遇到 SOF 尺寸不一致。LibRaw/rawpy 对 DJI 这种 DNG 做了专门处理（本软件使用
> rawpy，实测能正确得到 7680×7680）；若自己实现读取器，必须按上述公式重组。

---

## 4. 预览、XMP、EXIF、GPS

### XMP（两文件基本相同）

| 字段 | 值 |
|---|---|
| `drone-dji:ProductName` | **Avata360** |
| `drone-dji:GimbalPitchDegree` | −13.90 |
| `drone-dji:GimbalYawDegree` | +32.20 |
| `drone-dji:GimbalRollDegree` | 0.00 |
| `drone-dji:FlightPitchDegree` | +0.20 |
| `drone-dji:FlightYawDegree` | +60.70 |
| `drone-dji:FlightRollDegree` | −4.20 |
| `drone-dji:GpsLatitude` / `GpsLongitude` | +**.****** / +***.****** |
| `drone-dji:AbsoluteAltitude` / `RelativeAltitude` | *** m / *** m |
| `drone-dji:SensorTemperature` | 39.0 °C（DOWN）/ 36.0 °C（UP） |
| `drone-dji:WhiteBalanceCCT` | 6098 K |
| `drone-dji:ShutterType` | Electronic |
| `drone-dji:SensorFPS` | 2997/100（29.97） |

XMP 声明了 `GPano` 和 `Camera`（pix4d.com）命名空间，但没有实际 GPano 投影字段，
说明这两个 DNG 不是已拼好的等距柱状全景。

### EXIF

- `ExposureTime = 0.000667 s`（约 1/1500 s）
- `FNumber = 1.89`（官方规格 f/1.9）
- `ISO = 400`
- `FocalLength = 2.34 mm`（官方规格写实际焦距 2.5 mm；EXIF 值不能当标定真值）
- `BodySerialNumber` 与 XMP 的 `CameraSerialNumber` 一致
- DJI 私有 tag 40092（UTF-16LE）= `0.9.142`；40094 = `single`（拍摄模式）
- GPS IFD：**°**′**″N、***°**′**″E、*** m，WGS-84

---

## 5. DNGPrivateData 与 MakerNote：没有镜头标定

### DNGPrivateData（tag 50740）

- 两个文件均为 **62,490 B**，开头 13 字节 ASCII `[ae_dbg_info:`，随后 4 字节
  version=1。
- 由 13 个命名段组成（实测）：

| 偏移 | 段名 | 长度 (B) |
|---:|---|---:|
| 0 | `[ae_dbg_info:` | 10,254 |
| 10,254 | `[ae_histogram_info:` | 1,044 |
| 11,298 | `[ae_local_histogram:` | 2,069 |
| 13,367 | `[ae_liveview_histogram_info:` | 2,077 |
| 15,444 | `[ae_liveview_local_histogram:` | 10,030 |
| 25,474 | `[awb_dbg_data_v2:` | 14,354 |
| 39,828 | `[af_dbg_info:` | 5,134 |
| 44,962 | `[hiso:` | 1,031 |
| 45,993 | `[adj_dbg_info:` | 4,111 |
| 50,104 | `[sensor_id:` | 44 |
| 50,148 | `[hyperlapse_dbg_info:` | 30 |
| 50,178 | `[scap_info:` | 8,204 |
| 58,382 | `[sisr_info:` | 4,108 |

用途是 DJI 相机内部 AE/AWB/AF/直方图/ISO/传感器 ID 等调试数据，**不是标准 DNG
标定块**；整块没有 `kannala/calib/intrinsic/distort/fisheye` 等关键字，也没有
fx/fy/cx/cy/k1..k5 序列。

### MakerNote（tag 37500）

- Exif IFD 中，54 B 的裸 TIFF IFD，4 个条目：
  - tag 0x1001 BYTE 20（曝光/增益小结构）
  - tag 0x1002 UNDEFINED 44,475（protobuf wire 可解析的流水线/调参 blob）
  - tag 0x1003 SHORT 1 = 280
  - tag 0x1004 FLOAT 1 = 1.0
- 44,475 B blob 中出现大量 Avata 360 内部流水线节点名，如：
  `mdc_vision_observer_up/down`、`pano_stitch_*`、`pano_selfcali`、
  `1_selfcali_mini_fg_pose_match_down/up`、`pano_dsp_reprocess_Overlap_align`、
  `pano_calc_horizontal_correction_mesh`、`pano_polar_correction_reprocess`、
  `pano_dsp_cc_and_mbb_calc_blend` 等。
- 这些名称说明机内有“自标定 → GDC 畸变校正 → 重叠区对齐 → 水平/极线校正 → 颜色
  校正 + 多频段融合”的流水线，但**不是可直接读取的标定数值**。

**结论：DNG 照片本身不携带工厂镜头几何标定。** 工厂标定存在于 DJI `.OSV/.LRF`
视频的 `djmd` 元数据 `PanoDewarpParams` 中（Kannala-Brandt 5 径向项 + p1/p2，
3840×3840 像素域）；详见 `research/avata360_research.md`。

---

## 6. 这对“全景 RAW”到底是什么

- 每个 DNG = 一个镜头的 64MP 方形传感器原始图（7680×7680），视角约 200°。
- 官方规格的“8K 全景拍照 7680×3840（30MP）DNG”是**相机/软件拼接后**的输出；
  这两个文件是拼接前的 per-lens RAW（每张 69–73 MB，合计约 142 MB）。
- 两镜头光轴近似相反（相对旋转约 180°），在 80°–100° 环带存在重叠，可用于
  特征匹配自标定与接缝融合。
- 因此第三方软件需要：读取两个单镜头 DNG → 分别去马赛克 → 用鱼眼模型投影到
  同一球面 → 在重叠环融合 → 再按用户画幅做 2D 裁切。
