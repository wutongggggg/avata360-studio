# DJI Avata 360 双镜头 DNG 封装、工厂标定与开源拼接方案调研

调研日期：2026-11-30  
实机样本：`sample_DOWN.DNG`、`sample_UP.DNG`

**结论先行**

1. 两个 Avata 360 的 DNG 都是标准 TIFF/DNG 1.4 外壳，但 raw 码流有一个非标准细节：SubIFD0 的 tile 标签写 7680×7680，实际 Lossless JPEG（SOF3、16-bit、单分量）解码出来是 **3840×15360**，必须按“两行拼一行”重组才能得到 7680×7680 CFA 平面。复现见 §1.3。
2. DNG 里**没有发现可用的镜头几何标定**：标准 DNG 的 `CameraCalibration1/2`、`LensInfo`、`OpcodeList1/2/3` 全部缺失；`DNGPrivateData` 是 DJI 的 AE/AWB/AF/直方图调试数据容器；MakerNote 是流水线图与调参网格，没有 fx/fy/cx/cy 或 k1..k5。工厂标定实际存在于 `.OSV/.LRF` 的 `djmd` 元数据 `PanoDewarpParams` 中（§1.5–§1.7、§2.1–§2.2）。
3. 没有工厂标定文件时，最可行的路线是：用 PR #128 给出的、跨 5 个片段一致的 k1..k5/p1/p2 作为镜头模型先验，把每台镜头的 f、cx、cy 和相对旋转 R 作为自标定参数；在 80°–100° 重叠环上用 SIFT + Kabsch 求初值，再用 r(100°)=3840 px（FOV 200°）与实测镜头圆半径约 4000 px 作为绝对锚点联合优化（§3）。

---

## 1. DJI Avata 360 双镜头 DNG 封装实测

### 1.1 文件与顶层结构

| 项目 | `..._DOWN.DNG` | `..._UP.DNG` |
|---|---:|---:|
| 文件大小 | 72,485,376 B | 76,924,416 B |
| 字节序 | little-endian (`II`) | little-endian (`II`) |
| First IFD | 8 | 8 |
| IFD0 条目数 | 46 | 46 |
| SubIFD0 条目数 | 28 | 28 |
| SubIFD1 条目数 | 15 | 15 |
| `Make` / `Model` | DJI / FCA188 | DJI / FCA188 |
| `UniqueCameraModel` | `DJI FCA188` | `DJI FCA188` |
| `Software` | `10.00.06.90` | `10.00.06.90` |
| `DNGVersion` | 1.4.0.0 | 1.4.0.0 |
| `DNGBackwardVersion` | 1.3.0.0 | 1.3.0.0 |
| `CameraSerialNumber` | `SN-DOWN-REDACTED` | `SN-UP-REDACTED` |

- **IFD0**：`NewSubfileType=1`、160×160、3×8-bit、`Compression=7`、`PhotometricInterpretation=6`（YCbCr JPEG 缩略图），StripByteCounts 分别为 9,728 B（DOWN）/7,680 B（UP）。
- **SubIFD0**：raw 主图，`NewSubfileType=0`、`ImageWidth=ImageLength=7680`、`BitsPerSample=16`、`Compression=7`、`PhotometricInterpretation=32803`（CFA）、`SamplesPerPixel=1`、`PlanarConfiguration=1`。用 TIFF Tile 标签（322 TileWidth、323 TileLength、324 TileOffsets、325 TileByteCounts）描述，TileWidth=TileLength=7680；DOWN tile 数据 71,226,368 B，UP 75,978,752 B。
- **SubIFD1**：960×960、3×8-bit JPEG 预览，DOWN 1,031,168 B / UP 719,872 B。
- SubIFD0 还带一个 12,564 B 的私有 `PreviewImageBlob`（tag 51022），不是 raw 数据，也不是标定数据。

> 注意区分：官方规格里“全景照片 DNG 7680×3840（30MP）”指的是**拼接后的全景 DNG**；本样本的每镜头原始 DNG 是 **7680×7680**（两个镜头各一份），不要混淆。

### 1.2 CFA 与黑白电平

| 标签 | DOWN | UP |
|---|---|---|
| `CFARepeatPatternDim` | (2,2) | (2,2) |
| `CFAPattern` | **(1,2,0,1) = GBRG** | **(1,0,2,1) = GRBG** |
| `CFAPlaneColor` | (0,1,2) | (0,1,2) |
| `CFALayout` | 1（矩形） | 1（矩形） |
| `BlackLevelRepeatDim` | (2,2) | (2,2) |
| `BlackLevel` | 4×4096.0 | 4×4096.0 |
| `WhiteLevel` | 62400 | 62400 |
| `DefaultCropOrigin` / `DefaultCropSize` | (0,0) / (7680,7680) | (0,0) / (7680,7680) |
| `ActiveArea` | (0,0,7680,7680) | (0,0,7680,7680) |

说明：`CFAPattern` 的 0/1/2 分别对应 DNG 的 red/green/blue；因此 DOWN 的 2×2 单元是 `G B / R G`，UP 是 `G R / B G`。这直接影响去马赛克时的 OpenCV Bayer 常量选择，也是为什么不能把两个文件的 raw 用同一个 `COLOR_Bayer...` 常量处理。

### 1.3 raw 码流：SOF3 16-bit 与“行对打包”细节

SubIFD0 的 tile 数据开头（DOWN，偏移 1,259,008；UP，偏移 945,664）都是：

```
FF D8 FF C3 00 0B 10 0F 00 3C 00 01 00 11 00 ...
SOI  SOF3 len=11 precision=16 height=0x0F00(3840) width=0x3C00(15360) components=1
```

也就是说：

- `Compression=7` 在 CFA 图像下是 **Lossless JPEG**，标记为 **SOF3**，精度 **16 bit**，单分量（`components=1`），无 MCU 色度子采样。
- SOF3 里的尺寸不是 7680×7680，而是 **3840×15360**。`imagecodecs.ljpeg_decode(tile_bytes)` 实测返回 `(3840, 15360)` 的 `uint16` 数组；样本总数 3840×15360 = 7680×7680 = 58,982,400，正好等于 TIFF 声明的 tile 像素数。
- 重建 7680×7680 的正确方式是**行对拼接**：

```python
import imagecodecs
import numpy as np

# tile_bytes 来自 SubIFD0 的 TileOffsets/TileByteCounts
planar = imagecodecs.ljpeg_decode(tile_bytes)      # (3840, 15360), uint16
raw = planar.reshape(3840, 2, 7680).reshape(7680, 7680)  # 每存储行 = 两条传感器行首尾相接
```

我们以 960×960 JPEG 预览作参照验证：`raw[::8,::8]` 去黑电平、Gamma 后的灰度与预览的归一化相关系数为 **0.956（UP）/ 0.828（DOWN）**；转置、水平翻转、垂直翻转的相关系数都明显更低。这说明行对顺序是“第 2i 行在前、第 2i+1 行在后”。

**工程含义**：标准 TIFF/DNG 读取库按 `TileWidth=7680/TileLength=7680` 读这个 JPEG 时会遇到 SOF 尺寸不一致；按行对重组是实测可行的读法。若直接用 Pillow，只能打开 IFD0 的 160×160 预览（`n_frames=1`），不能读 raw。

### 1.4 预览、XMP、EXIF、GPS

**XMP**（两文件基本相同，只有传感器温度和序列号不同）：

| 字段 | 值 |
|---|---|
| `drone-dji:ProductName` | `Avata360` |
| `drone-dji:Version` | `1.6` |
| `drone-dji:GimbalPitchDegree` | `-13.90` |
| `drone-dji:GimbalYawDegree` | `+32.20` |
| `drone-dji:GimbalRollDegree` | `+0.00` |
| `drone-dji:FlightRollDegree` | `-4.20` |
| `drone-dji:FlightYawDegree` | `+60.70` |
| `drone-dji:FlightPitchDegree` | `+0.20` |
| `drone-dji:GpsLatitude` / `GpsLongitude` | `+**.******` / `+***.******` |
| `drone-dji:AbsoluteAltitude` / `RelativeAltitude` | `***` / `***` |
| `drone-dji:SensorTemperature` | `39.0`（DOWN）/ `36.0`（UP） |
| `drone-dji:WhiteBalanceCCT` | `6098` |
| `drone-dji:SensorFPS` | `2997/100`（29.97） |
| `drone-dji:ShutterType` | `Electronic` |
| `drone-dji:LensPosition` / `LensInfinitePosition` / `LensTemperature` | `0` / `0` / `0.000000` |
| `drone-dji:ImuDataValue` | `0.000000,0.000000,0.000000,0.000000`（空值） |
| `drone-dji:SelfData` / `SelectAngle` | 空字符串 |

XMP 声明了 `GPano` 和 `Camera`（pix4d.com/camera/1.0）命名空间，但**没有实际的 GPano 投影字段，也没有 Camera 标定字段**；这说明这两个 DNG 是“每镜头原始图”，不是已经拼好的等距柱状全景。

**EXIF**（Exif IFD @1094，33 项）：

- `ExposureTime = 0.000667 s`（约 1/1500）、`FNumber = 1.89`、`ISO = 400`、`ExposureBias = 0`。
- `FocalLength = 2.34 mm`，`LensSpecification = (2.34, 2.34, 1.9, 1.9)`；官方规格写“实际焦距 2.5 mm / 光圈 f/1.9”，EXIF 的 2.34 mm 与规格有差异，**不能把 EXIF 焦距当作标定真值**。
- `BodySerialNumber` 与 XMP 的 `CameraSerialNumber` 一致。
- DJI 私有标签 40092（UTF-16LE）解码为 `0.9.142`（固件/算法版本），40094 解码为 `single`（拍摄模式）。

**GPS IFD**：lat 28°41′2.13″、lon 117°48′19.7″、alt *** m，与 XMP 一致；GPS 标签 18 为 `WGS-84`。

### 1.5 `DNGPrivateData`（tag 50740）的实测格式

公开资料中没有找到 `[ae_dbg_info:` 这一 DJI DNG 私有块的正式格式文档；以下是我们对两个文件的直接解析结果（两文件布局相同，总长均为 **62,490 B**）：

- 起始 13 字节为 ASCII `[ae_dbg_info:`，随后 4 字节 little-endian 整数 `01 00 00 00`（version=1）。
- 整个块由多个“命名段”首尾相接组成：每段以 `[name:` 开头、以 `]` 结束并零填充，段边界固定；总长 62,490 B，最后一段以 `]` 收尾。
- 段名与长度（DOWN/UP 相同）：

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

- `[sensor_id:` 段内容为 `[sensor_id:SN-DOWN-REDACTED`（DOWN）/ `[sensor_id:SN-UP-REDACTED`（UP），与 `CameraSerialNumber` 一致。
- `[ae_dbg_info:` 段在 13 字节标记和 4 字节 version 之后还有 10,236 B，即 2,559 个 4 字节字；按 float 读取会混入整数位模式（出现极大值），说明它不是一个纯 float 数组，而是打包的调试结构。
- `[scap_info:`、`[sisr_info:` 等段 99% 以上字节为 0（基本是预留/空段）。

**用途判断**：这是 DJI 相机内部 AE/AWB/AF/直方图/高 ISO/延时摄影等调试数据的固定容量 dump，用于产线/算法调试，不是 DNG 标准标定块，也不是给第三方读取的镜头标定。整块扫描没有出现任何 `fx/fy/cx/cy/k1..k5` 形式的镜头参数。

### 1.6 `MakerNote`（tag 37500）与其中的 protobuf 内容

`MakerNote` 在 Exif IFD 中，tag 37500，type=UNDEFINED，count=**54 B**，偏移 1610。它不是常见的 `"DJI"` 头，而是裸的 little-endian TIFF IFD：

| 条目 | tag | 类型 | count | 值/文件偏移 | 说明 |
|---|---:|---|---:|---|---|
| 1 | 0x1001 | BYTE | 20 | 173,288 | 20 B 小结构（含一个约 0.000177 的 float 与 189/400 等整数，疑似曝光/增益参数） |
| 2 | 0x1002 | UNDEFINED | 44,475 | 173,308 | 主 blob，protobuf-wire 可解析 |
| 3 | 0x1003 | SHORT | 1 | 280 | 小整数 |
| 4 | 0x1004 | FLOAT | 1 | 1.0 | 小常数 |

`0x1002` 的 44,475 B blob 可以按 protobuf wire format 解析出 4 个顶层 length-delimited 字段：

| 顶层字段 | 长度 (B) | 内容 |
|---|---:|---|
| 1 | 16,675 | 流水线 DAG 节点名列表（可打印字符串大量出现） |
| 2 | 1,539 | 二进制配置（未发现可读名称） |
| 3 | 9,214 | 二进制网格/调参数据 |
| 4 | 17,033 | 含 `tmc14_loc_drc`、`tmc14_yltm_mesh`、`tmc14_gtm` 的调参网格 |

字段 1 里能看到大量 Avata 360 相机内部流水线节点名，例如：

- `mdc_vision_observer_up` / `mdc_vision_observer_down`
- `pano_stitch_dow` / `pano_stitch_sur` / `pano_stitch_tk` / `pano_stitch_lv`
- `pano_selfcali`、`disp_null_selfcali`、`down_selfcali_yuv_meta_merge`、`up_selfcali_yuv_meta_merge`
- `1_selfcali_mini_fg_pose_match_down`、`1_selfcali_mini_fg_pose_match_up`
- `1_0f_large_pano_dsp_reprocess_Overlap_align`
- `1_0f_large_pano_calc_horizontal_correction_mesh`
- `1_0f_large_pano_polar_correction_reprocess`
- `1_0f_large_pano_dsp_cc_and_mbb_calc_blend`
- `1_0f_large_pano_lens_and_motion_detection_mask`
- 大量 `gdc_warp` / `gdc_horizontal_correction` / `gdc_reprocess` 节点

这些名字直接说明 Avata 360 机内存在一套**全景自标定/前景位姿匹配（fg_pose_match_down/up）→ GDC 畸变校正 → 重叠区对齐 → 水平/极线校正 → 颜色校正 + 多频段混合**的流水线。它是“机内自标定可行”的强证据，但它是流水线配置，不是可直接读取的标定数值。

### 1.7 DNG 里到底有没有镜头标定？——明确结论：未发现

我们做了三类检查，结论都是否定：

1. **标准 DNG 标定标签缺失**：`CameraCalibration1`（50723）、`CameraCalibration2`（50724）、`LensInfo`（50736）、`OpcodeList1/2/3`（50757/50758/50759）、`CameraCalibrationSignature`（50931）在 IFD0、SubIFD0、SubIFD1 中全部不存在。
2. **`DNGPrivateData` 不是标定块**：62,490 B 的 13 个命名段全部是 AE/AWB/AF/直方图/ISO/传感器 ID/延时摄影/`scap`/`sisr` 等调试数据；整块扫描没有 `kannala`、`calib`、`intrinsic`、`distort`、`fisheye` 等关键词，也没有与工厂 fx 1038/1047 或 k1..k5 序列匹配的 float 序列。
3. **MakerNote 不是标定块**：54 B IFD + 44,475 B 流水线/调参 blob；全 blob 中没有 900–1200 范围的 fx 类 float，也没有 k1..k5 序列；字段 1 的字符串是 DAG 节点名，字段 3/4 是 `tmc14_*` 调参网格。

因此：**DNG 照片本身不携带工厂镜头几何标定**（至少不以标准 DNG 标签、`DNGPrivateData` 或 MakerNote 的可读形式存在）。工厂标定可以在 `.OSV/.LRF` 视频的 `djmd` 元数据 `PanoDewarpParams` 中找到（见 §2.1、§2.2）；DNG 照片路径若要使用工厂标定，需要从同机型的视频文件或外部标定文件导入，或按 §3 自标定。

> 可靠性提醒：PanoVolo 2026-08-13 的技术通告提到 Avata 360 固件偶发产生“全白 DNG”（raw 严重过曝，但内嵌 JPEG 预览正常）。因此 DNG 读取器应同时检查 raw 的 `BlackLevel/WhiteLevel` 和预览亮度，发现异常时不要静默继续拼接。来源：[PanoVolo Technical Notice](https://www.panovolo.com/2026/08/13/technical-notice-white-dngs-captured-with-avata-360/)。

---

## 2. GitHub 项目调研

检索方式：`api.github.com`（`github.com` 直连不稳定）。`q=avata360 dng`、`q=avata 360 dng`、`q=avata360 calibration` 均为 0 个仓库；`q="Avata 360"` 返回 11 个仓库，其中与拼接/标定直接相关的只有 `DSPROPT/avata360-studio` 与 `zekepari/osv-to-pano`，其余是 viewer、检测器或空仓库。以下按重要度排列。

### 2.1 `harry7557558/spirula-studio` PR #128（最重要）

- 仓库：<https://github.com/harry7557558/spirula-studio>（GPL-3.0，约 2,678 stars，默认分支 `master`）
- PR：<https://github.com/harry7557558/spirula-studio/pull/128>  
  标题：`sfm: DJI Avata 360 telemetry, attitude and factory lens calibration`  
  作者 `debsahu`，2026-09-30 创建，**2026-10-01 合并**；5 commits、16 files、+1,848/−62。
- 关键文件：
  - `src/sfm/core/LensCalibration.h`：<https://github.com/harry7557558/spirula-studio/blob/master/src/sfm/core/LensCalibration.h#L56-L121>
  - `src/sfm/core/Telemetry.cpp`（`djmd_lenses`）：<https://github.com/harry7557558/spirula-studio/blob/master/src/sfm/core/Telemetry.cpp#L1975-L2010>
  - `docs/notes/imu-gps-for-sfm.md` §2.3（字段表和实测）：<https://github.com/harry7557558/spirula-studio/blob/master/docs/notes/imu-gps-for-sfm.md#L255-L293>
  - `src/sfm/tests/sfm_lens_calib_test.cpp`（真实 Avata 标定样例）：<https://github.com/harry7557558/spirula-studio/blob/master/src/sfm/tests/sfm_lens_calib_test.cpp#L27-L50>

#### 2.1.1 `PanoDewarpParams` 的字段与模型

PR 说明：`StreamMeta.5`（即路径 `2.5`）是 `PanoDewarpParams`，包含 24 个 `DewarpParams` 条目；只有 `2.5.3`（`native_refine_far_slave`）和 `2.5.4`（`native_refine_far_master`）在读取的每个片段中都有数据，其余 22 个为空。**模型是 Kannala-Brandt 5 个径向项 + 切向 p1/p2，像素坐标定义在 3840×3840 帧上**。

逐条字段（全部 f32）：

| 字段号 | 含义 |
|---:|---|
| 1,2,3,4 | `fx, fy, cx, cy`，单位是 **3840×3840 帧的像素**（实测 fx=fy 到 0.02%） |
| 5,6,7,8,15 | `k1..k5`：`theta_d = theta * (1 + k1*theta^2 + k2*theta^4 + k3*theta^6 + k4*theta^8 + k5*theta^10)`，`r = f * theta_d` |
| 20（packed，2 个 f32） | `p1, p2`，作用在 equidistant 坐标上，约定同 `THIN_PRISM_FISHEYE` |
| 10,11 | `width, height`（3840,3840） |
| 12,13,14 | `yaw, pitch, roll`（度）；26/28 为四元数（该 PR 未读） |
| 24 | `lens_model`，实测所有片段为 **8**，读取器只接受 8 |
| 25,31 | 温度（°C）与温度补偿系数 k |

PR 的实测结论（对理解 DNG 标定很关键）：

- `k1..k5` 和 `p` 在读取的 5 个片段中**完全一致**；`fx, cx, cy`（以及 slave 的 yaw）逐片段变化最多约 **1 px / 3 px**（在 3840 域），所以每个片段必须用自己的头信息。
- **k5 是必要的第五个径向项**：没有 k5 时多项式在 master 86.9°、slave 90.1° 处就“翻转”（不再单调），到不了图像圆；有 k5 时 `r(100°) = 1917 px（master）/ 1920 px（slave）`，即 3840 帧的半宽。
- **master 是视频 track 0（cam0），slave 是 track 1**。对 DJI Studio 的 equirect 导出做比对（一个悬停片段、每镜头约 2,200 个 SIFT 匹配、每个候选拟合一个旋转）：
  - master 放在 track 0：中位误差 **0.55 px**；把 slave 的匹配集放上去：2.2 px。
  - slave 放在 track 1：**1.07 px**；把 master 的匹配集放上去：4.6 px。
  - 无拼接的镜头对镜头（37 m 飞行、边缘重叠、2,500/1,700 匹配）：**0.88 / 0.90 px**；master/slave 对调：**6.2 / 8.4 px**。
- **p1/p2 的符号和顺序正确**：去掉切向项会差 2.0–2.2 px；对调差 1.4–1.7 倍；取反差 2–3 倍。0.5 px 的主点平移无法分辨（0.55 vs 0.57 px），所以像素中心约定按代码：像素 i 的中心就是 i。
- spirula 的鱼眼模型只到 k4，因此 `LensCalibration.h` 把 5 项径向曲线**以焦距自由、拟合到内切圆**的方式重新拟合成 4 项：最坏误差 **1.97 px（master）/ 1.22 px（slave）**；镜头对镜头中位误差 0.98 / 0.88 px。

#### 2.1.2 `LensCalibration.h` 的重拟合逻辑（可直接复用）

`lensParams()` 的核心步骤（对应源码 61–120 行）：

1. 检查模型为 `ThinPrismFisheye` 或 `OpenCVFisheye`，且 `fx>0`、宽高有效。
2. 定义 `thetaD(th) = th*(1 + th²*(k1 + th²*(k2 + th²*(k3 + th²*(k4 + th²*k5)))))`。
3. 用二分法求 `theta_max`：使 `fx * thetaD(theta_max) = 0.5 * min(width, height)`，即拟合到**内切圆**（3840 帧的 1920 px）。
4. 在 `[0, theta_max]` 上对 `theta_d` 做最小二乘，基函数为 `theta, theta^3, theta^5, theta^7, theta^9`（5 个系数），得到 `a0..a4`。
5. `s=a0`，`fx=l.fx*s`，`k1=a1/s ... k4=a4/s`；`p1,p2` 除以 `s`；输出 COLMAP 参数：
   - `THIN_PRISM_FISHEYE`: `{fx, fy, cx, cy, k1, k2, p1, p2, k3, k4, 0, 0}`
   - `OPENCV_FISHEYE`: `{fx, fy, cx, cy, k1, k2, k3, k4}`

这段代码就是“把工厂 KB5 转成 COLMAP 鱼眼模型”的参考实现，误差上界和参数顺序都可以直接照搬。

#### 2.1.3 真实 Avata 360 标定样例（3840 域）

`sfm_lens_calib_test.cpp` 第 27–50 行固化了真实片段读出的 master/slave 参数，可作为自标定的强先验：

| 参数 | master（track 0） | slave（track 1） |
|---|---:|---:|
| `fx` | 1038.1936 | 1046.979 |
| `fy` | 1038.35229 | 1047.15088 |
| `cx` | 1926.75354 | 1906.91724 |
| `cy` | 1923.78381 | 1911.23059 |
| `k1` | 0.0909626037 | 0.0674323887 |
| `k2` | -0.0467612185 | -0.0157264061 |
| `k3` | 0.0301645789 | 0.0115848193 |
| `k4` | -0.0117680114 | -0.00665603066 |
| `k5` | 0.00143191358 | 0.000904370507 |
| `p1` | -0.000353124284 | 0.000813371211 |
| `p2` | -0.000570476695 | 0.000434809597 |

若 DNG 7680×7680 与视频 3840×3840 是同一镜头/同一传感器（2×2 binning 的像素关系），则 **f、cx、cy 乘 2、k/p 不变**，得到 DNG 初值：master `fx≈2076.4, cx≈3853.5, cy≈3847.6`；slave `fx≈2094.0, cx≈3813.8, cy≈3822.5`。实际 DNG 可能还有轻微裁切/缩放，建议把它们作为 ±2% 的初值而不是硬约束。

#### 2.1.4 PR 的其他可用结论

- 该 PR 还修正了 Avata 的 telemetry 字段号：clip rate `1.8`、fps `1.9`、GPS `3.4.4.1.{2,3}`（度）、绝对高度 `3.4.4.2`（mm）、相对高度 `3.4.5.1`（f32 mm）、ISO `3.2.3.1`、快门 `3.2.4.1`（两个 varint n/d）、色温 `3.2.6.1`。Avata **没有 focal 字段、没有逐帧加速度计**；姿态是 4 kHz 融合四元数，世界 z-down，存在符号歧义，需要通过位姿拟合判别。
- 精度对比：在同一飞行上，使用工厂标定与手工 `--focal 1222.3` 的 bundle adjustment 精度几乎相同（重投影中位 0.882 vs 0.877 px；GPS 距离 p50 0.77 vs 0.66 m），但工厂标定让 matching 阶段从 6:07 降到 4:06。结论：**工厂标定的价值主要是免调焦和加速匹配，不是绝对精度**。
- 该 PR 只处理 `.OSV`/`.LRF` 视频，不处理 DNG；但 `PanoDewarpParams` 的字段和数值对 DNG 自标定同样适用（同一镜头）。

### 2.2 `DSPROPT/avata360-studio`：`DjmdParser.cpp`

- 仓库：<https://github.com/DSPROPT/avata360-studio>（MIT，2026-11-27 创建，当前 1 star，默认分支 `main`）
- 源码：<https://github.com/DSPROPT/avata360-studio/blob/main/src/core/DjmdParser.cpp>、<https://github.com/DSPROPT/avata360-studio/blob/main/src/core/DjmdParser.h>
- README 明确写的是 **Linux `.OSV`/`.LRF` viewer/exporter**，不是 DNG 工具；其“Factory Optical Calibration (djmd)”从视频容器内嵌 protobuf 读取，而不是从 DNG。

`DjmdParser::parseLensMsg` 的字段映射（源码 66–100 行）：

| 字段 | 含义 |
|---:|---|
| 1 | `fx`（读到即 `valid=true`） |
| 2 | `fy` |
| 3 | `cx` |
| 4 | `cy` |
| 5,6,7,8 | `k1..k4` |
| 15 | `k5` |
| 10,11 | `sensorW, sensorH`（默认 3840×3840） |
| 26（length-delimited） | 四元数 `qx,qy,qz,qw`（f32，按 x,y,z,w 存） |

`AvataCalibration::computeExtrinsicMatrices()`（源码 104–121 行）给出工厂外参对齐：

```
R_cam = Rz(+90°) * Q_xyzw * Rz(-90°)
```

其中 `Q` 来自字段 26 的四元数；`topLens`（Stream 0，upward fisheye）和 `bottomLens`（Stream 1，downward fisheye）分别计算。若无有效四元数，`R1_cam` 回退为 `diag(-1,1,-1)`。头文件默认值 `fx=fy=1041, cx=cy=1920, sensor=3840×3840`。

**注意**：这段代码的像素域是视频的 3840×3840，不是 DNG 的 7680×7680；但字段号（1–8,15,26）与 PR #128 完全吻合。DSPROPT 没有实现“从 DNG 读取”或“把视频标定缩放到 DNG”。

### 2.3 `zekepari/osv-to-pano`：缝线、DIS 光流与 DJI 自标定线索

- 仓库：<https://github.com/zekepari/osv-to-pano>（MIT，2026-09-06，1 star）
- 支持范围：DJI Avata 360 `.OSV`，成对 3840×3840 HEVC、60000/1001 fps、WAB530 metadata；**不支持 DNG 照片**（README 明确 “one DJI Avata 360 layout: paired 3840×3840 HEVC tracks”）。
- 关键文档：
  - `docs/native-pipeline.md`：<https://github.com/zekepari/osv-to-pano/blob/main/docs/native-pipeline.md>
  - `docs/stitching-research.md`：<https://github.com/zekepari/osv-to-pano/blob/main/docs/stitching-research.md>
  - `src/osv_pano/seam_strip.py`：<https://github.com/zekepari/osv-to-pano/blob/main/src/osv_pano/seam_strip.py>

#### 2.3.1 固定缝线算法（可直接移植到 DNG 静止图像）

README 的固定行为表：

| 项目 | 行为 |
|---|---|
| Panorama | 7680×3840 |
| Calibration | 内嵌 refined lens profiles（`native_refine_far_*`） |
| Seam | 相机对齐的窄条带（camera-aligned strip），双向 DIS 光流，周期最小代价路径 |
| Blend | 固定的一行线性混合 |
| Temporal | 每帧最多移动 1 个分析行 |

`seam_strip.py` 的常量与实现：

- `FLOW_HEIGHT = 48`、`SEAM_WIDTH = 120`、`CROP_START = 6`、`CROP_STOP = 42`（即只用 48 行中的 36 行作为有效搜索带）；
- `cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)`，双向光流；
- `periodic_seam()`：逐列动态规划，允许同行走/上下相邻行走，最后闭合首尾（周期约束），并限制相邻列移动 ≤1 行；
- 成本包含前向/反向流一致性、垂直流梯度、离带中心距离、无效区域惩罚、相对上一帧缝线的距离；`docs/native-pipeline.md` 记录 DJI 原生 `findHorizontalSeamFast` 的 DP 形式：

```
D(x,y) = C(x,y) + min(D(x-1,y), D(x-1,y-1)+0.1, D(x-1,y+1)+0.1)
```

- 原生参数（来自二进制 trace）：48 行流带、裁剪行 `[6,42)`、120×36 搜索网格；中心系数 0.15、时间系数 5、时间距离 2、对角惩罚 0.1。`osv-to-pano` 的实现是独立选择，不声称与 DJI 完全一致。

#### 2.3.2 DJI 机内自标定线索（对 §3 很重要）

`docs/stitching-research.md` 对 DJI Studio 1.2.11 build 28782（macOS arm64）的静态检查发现：

- 存在 **`libpano_selfcali.dylib`**（SHA-256 `c1afef0a7c4bce752155bd7f44d0175b183f593816a762d5ba6d5478c31a8e7e`）；其自标定流程用 `goodFeaturesToTrack` 检测角点，再用金字塔 Lucas–Kanade 光流跟踪；优化器比较更新前后的误差，拒绝“改善不足”和“焦距/主点变化过大”的更新，接受的标定可以保存。
- `DualStitcher`（SHA-256 `b8efe6f694ff20107c16f6b4b091e98b9f49e9418eab69e7a92919c1a9a05037`）使用神经光流、`PISFlowAi::calcBidirection`、`EMAFilterFused` 等；还有 `NNColorSeamProcessor`、`SunGlarePass` 等颜色/眩光分支。
- 该文档明确说“确切的优化参数集、单位和导出激活条件仍未解决”，但它证明 DJI 的机内全景确实做了图像驱动的标定 refinement，而不是只靠出厂参数。

这与我们 DNG MakerNote 中看到的 `1_selfcali_mini_fg_pose_match_down/up`、`pano_selfcali` 节点名互相印证。

### 2.4 `wagatan/Avata360tool`

- 仓库：<https://github.com/wagatan/Avata360tool>
- 实际状态：**空仓库**。GitHub API 返回 `size=0`、`created_at=2026-05-10T23:15:19Z`、`pushed_at` 同一天、`stargazers=0`、无 license；`/commits` 返回 409（empty repository），`/releases` 为 0。README/描述只有日文“Avata360用の便利ツールです。”（Avata360 的便利工具）。
- 结论：无法提取任何模型、参数或算法；不能作为技术依据。

### 2.5 `PanoCool`

- 产品页：<https://pano.cool/tools/stitcher>
- 使用指南：<https://docs.pano.cool/how-to-stitch-dji-avata-360-photos-for-free-panocool-stitcher-guide>
- 事实：PanoCool Stitcher 是一个**免费网页工具**，支持把 Avata 360 的 UP/DOWN 双鱼眼图（**DNG 或 JPG**）拖拽上传，实时预览，手动旋转/倾斜调整地平线，点击 Merge 后下载高分辨率 equirectangular 全景；也支持内置编辑/分享。
- 局限：**闭源、无公开算法**。GitHub 上的 `PanoCool/panocool-stitcher-releases`（<https://github.com/PanoCool/panocool-stitcher-releases>）是空仓库（size=0，0 releases），没有代码或标定参数。它适合做结果对照/快速出图，不适合需要离线、可复现或原始 16-bit 精度的工程管线。

### 2.6 其他相关项目/商业工具

- **PanoVolo 1.12.0**（商业，Windows/macOS，2026-08-06）：官方公告称支持 Avata 360 DNG，采用“custom dual fisheye stitching algorithm, fisheye detection, **5-stage optical distortion correction** and high quality **optical flow overlap blending**”，可输出 linear DNG / 16-bit TIFF / JPEG，支持批处理。可作为闭源商业基线。来源：<https://www.panovolo.com/2026/08/06/panovolo-1-12-0-released-with-dji-avata-360-support/>。
- **PTGui Pro 社区流程**：DJI 论坛教程的典型做法是“上下两个 DNG 鱼眼照片 → Lightroom 调光调色 → 导出 JPG → 两个 JPG 导入 PTGui Pro”手工拼接；这印证了 DNG 本身不带可用的拼接标定，也说明通用拼接器需要人工控制点。来源：<https://bbs.dji.com/pro/detail?tid=713163>（页面正文抓取为空，仅引搜索结果摘要）。
- **`itaim18/avata360-viewer`**：<https://github.com/itaim18/avata360-viewer>，把两次 Avata 360 飞行做成 Gaussian splat / mesh / point cloud 的 Web viewer；不是 DNG 拼接器，但说明 Avata 360 数据可进入 3D 重建流程。
- **PanoForge**（Osmo 360，非 Avata）：<https://github.com/Belenos-Toutatis/PanoForge>，`osv-to-pano` README 明确说其 calibration path “not validated for this Avata layout”。

---

## 3. 没有工厂标定文件时：一对 DNG 的自标定推荐方案

目标：仅用 `DOWN.DNG` + `UP.DNG`，估计两个镜头的 KB5（或简化）模型和相对旋转 R，使重叠环的重投影误差达到 1–2 px，并输出可拼接的 equirect。

### 3.1 总体流程

```
DNG 解码（行对重组）
  → 去黑电平/归一化 → 生成去马赛克灰度/绿色通道
  → 按当前模型把 80°–100° 环重投影成条带（柱面/球面展开）
  → SIFT + ratio test + 互检 + RANSAC
  → Kabsch/SVD 求相对旋转 R
  → 联合优化（f, cx, cy, k1, k2, R；固定高阶项或加先验）
  → 用 FOV 200° / 镜头圆半径锚点验收
  → 全分辨率 equirect 重采样 + 缝线融合
```

### 3.2 模型与参数

采用与工厂一致的 Kannala-Brandt 模型：

```
theta_d(theta) = theta * (1 + k1*theta^2 + k2*theta^4 + k3*theta^6 + k4*theta^8 + k5*theta^10)
r = f * theta_d(theta)
u = f * theta_d(theta) * cos(phi) + cx
v = f * theta_d(theta) * sin(phi) + cy
```

其中 `theta` 是入射光线与光轴的夹角，`phi` 是像平面方位角；`p1,p2` 可按 THIN_PRISM_FISHEYE 的 equidistant 坐标加入（如果匹配点足够多）。DNG 7680 下建议：

- **固定项**：`k3,k4,k5`（以及 `p1,p2`）使用 §2.1.3 的通用值。PR 实测这些高阶项在 5 个片段中完全一致，说明它们主要是镜头设计值，不是每台装配差异；这能极大降低单对图的参数自由度。
- **自由项（Tier A，推荐）**：每镜头 `f, cx, cy`（6 个）+ 相对旋转 `R`（3 个旋转向量参数）= **9 个参数**。
- **自由项（Tier B，有足够纹理/多对图时）**：每镜头再加 `k1,k2`（4 个），共 **13 个参数**；`k3..k5` 固定。
- **不推荐**：单对 DNG 同时自由 k1..k5、p1、p2、cx/cy、f 全部放开——径向畸变与焦距/主点强耦合，单环匹配的约束不足以稳定辨识。

### 3.3 初值与绝对锚点

#### 3.3.1 FOV 200° 锚点

官方规格：Avata 360 镜头 **FOV 200°**，实际焦距 2.5 mm，光圈 f/1.9，双 1/1.1" 方形 CMOS、单传感器 6400 万像素；全景照片 DNG 输出 7680×3840（30MP 模式）/15360×7680（120MP 模式）。来源：[DJI Avata 360 技术参数](https://www.dji.com/cn/avata-360/specs)。

PR #128 在 3840 视频帧上的工厂标定实测：`r(100°) = 1917.3 px（master）/ 1920.6 px（slave）`，即 100° 正好落在 3840 帧的**半宽**（1920 px）。等比放大到 7680 DNG：`r(100°) ≈ 3835 / 3841 px`，可取 **3840 px** 作为硬锚点。也就是说，对 7680 图像：

```
f * theta_d(100°) = 3840  (±2 px)
```

如果完全不知道 k 值，可先用 `k=0` 得到 `f0 = 3840 / (100° in rad) = 2200.2 px`；如果把 §2.1.3 的全套 k1..k5 代入，则 `f≈2076/2093 px`（master/slave），这正是推荐初值。

#### 3.3.2 镜头圆半径锚点

我们对 DNG raw 实测（行对重组后）：
- 图像中心到 `r≈3900 px` 仍有内容，`r≈4100 px` 之外基本是黑电平（`BlackLevel=4096`，角落均值约 4,097–4,135）；
- 径向亮度陡降发生在 **r≈4000 px**，即约为画幅宽度的 52.1%，比半宽 3840 px 大约 160 px（4.2%）。

因此建议：
- 用 `r(100°)=3840 px` 固定 FOV 标尺；
- 把 **`R_circle≈4000 px`** 作为“有效像场边界”，用于：① 限制重采样范围（`r>4000` 不采样）；② 要求 `theta_d(theta)` 在 `[0,100°]` 单调、`r(100°)≤R_circle`；③ 若使用更高阶模型，把 `r(R_circle)` 作为软约束而不是硬性 100°（因为镜头圆边缘可能对应约 102–108°，不要与标称 FOV 混淆）。
- 这样可以避免把“半宽 3840”和“圆半径 4000”混为一谈。

#### 3.3.3 master/slave 与 DOWN/UP 的对应

PR 说 master=video track 0、slave=track 1；DSPROPT 注释说 Stream 0=upward、Stream 1=downward。因此一个可检验的假设是 **UP↔master、DOWN↔slave**。但公开资料没有明确物理映射，建议两种分配都跑一遍，取重投影误差小者：

- 正确分配：镜头对镜头中位误差约 **0.9 px**；
- 错误分配：约 **6–8 px**（PR 的 swap 实测 6.2/8.4 px）。这是非常强的判别信号。

### 3.4 SIFT 80°–100° 重叠环匹配

1. **预处理**：raw 行对重组后减去 4096，按 `(62400-4096)` 归一化；SIFT 只用绿色通道或 2×2 绿色平均的半分辨率图（3840×3840），避免去马赛克伪色；对灰度做 CLAHE（clipLimit≈2.0, tile 8×8），提升天空/地面弱纹理。
2. **环带重投影**：对每个镜头，按当前 KB 模型把 `theta∈[75°,100°]`、`phi∈[0,360°)` 采样成一张 `4096×512` 的“环带全景”（经度 360°、纬度 25°，两端 wrap）。这一步把鱼眼的大畸变局部拉直，SIFT 的尺度和旋转不变性才可靠。
3. **SIFT 参数建议**：`cv2.SIFT_create(nfeatures=50000, contrastThreshold=0.005, edgeThreshold=15, sigma=1.2)`；`BFMatcher(NORM_L2)` + Lowe ratio 0.75 + 双向互检；用 RANSAC 先剔除明显错误（可用 3D 角距阈值 2°）。
4. **匹配数量目标**：至少 200–500 对高质量内点；若少于 100 对，改用 DIS 光流/手动控制点补充。PR 的成功案例用到每镜头约 2,200 个 SIFT 匹配。
5. **注意**：80°–100° 环在两镜头上对应同一物理方向，但两镜头的曝光/白平衡/天空-地面内容差异很大；可分别对两个环带做局部直方图均衡，或只用梯度/相位一致性特征。

### 3.5 Kabsch 估计相对旋转

对每一对匹配，把像素 `(u,v)` 按当前模型反算成单位视线向量 `x = (sinθ cosφ, sinθ sinφ, cosθ)`（镜头坐标系，z 为光轴）。令 `a_i` 为 DOWN 镜头的向量，`b_i` 为 UP 镜头的向量，求 `R`（UP→DOWN）最小化：

```
R* = argmin_R Σ_i w_i || a_i - R b_i ||^2
```

闭式解（Kabsch/Wahba）：

```
H = Σ_i w_i a_i b_i^T
H = U S V^T
R = V * diag(1, 1, det(V U^T)) * U^T
```

实践细节：
- 先用 RANSAC（每次随机取 3 对，阈值 1–2°，2000 次）选内点，再在全部内点上做 SVD；
- 若两镜头初始模型很差，可先用 `cv2.findHomography`/`estimateAffinePartial2D` 在环带图上粗对齐，再进入 3D Kabsch；
- 输出 `R` 后检查 `det(R)=+1`、旋转角接近 180°（两镜头背对）；
- 每次更新 `f/cx/cy` 后重新计算视线向量和 Kabsch，迭代 2–3 次。

### 3.6 联合优化

**残差**：对每个匹配 i，计算角度残差（弧度）

```
e_i = angle( ray_D(p_i^D; theta_D), R * ray_U(p_i^U; theta_U) )
```

取切平面上的二维分量（或直接用 `acos(dot)` 的标量），权重 `w_i = cos(theta_i)`（等面积加权），损失用 `soft_l1`（`f_scale≈0.5 px / f`）。同时加入：

- **FOV 锚点**：`f_D * thetaD_D(100°) - 3840 = 0`，`f_U * thetaD_U(100°) - 3840 = 0`，σ≈2 px（可改为软约束）。
- **主点先验**：`cx,cy` 以 3840 为中心，σ≈30 px；若用 §2.1.3 的工厂初值，则 σ≈20 px。
- **焦距先验**：`f_D≈2076.4`、`f_U≈2094.0`（若采用 UP=master），σ≈20 px（1%）。
- **k1,k2 先验**（Tier B）：master `0.091/-0.0468`、slave `0.0674/-0.0157`，σ≈0.005；k3..k5 固定。
- **单调性约束**：对 θ∈[0,100°] 采样，要求 `d r/dθ > 0`；若不满足，拒绝该组参数（PR 已证明没有 k5 时会在 87–90° 翻转）。
- **圆边界约束**：`r(100°) ≤ 4000`，且 `r(θ)` 在 `[0,100°]` 内不超过 4000。

**求解器**：Ceres Solver（自动微分/数值微分）或 `scipy.optimize.least_squares(method='trf', loss='soft_l1')`。建议多起点：`f` 在 ±2% 内 3 个值、`cx/cy` 在 ±30 px 内 3×3 网格、`k1/k2` 用先验 ±0.01；取鲁棒代价最小且单调性通过的解。

**Tier A 参数化**（推荐）：
- 未知量：`f_D, cx_D, cy_D, f_U, cx_U, cy_U`（6）+ `rvec`（3）= 9。
- 固定：`k1..k5,p1,p2` 用 §2.1.3 通用值（若 DOWN/UP 对应 slave/master，则用相应列）。
- 这是“单对 DNG”最稳的方案；即使没有工厂文件，也可以把 PR 的通用 k 值当作“同型号先验”。

**Tier B**：放开 `k1,k2`（每镜头各 2 个），共 13 参数；要求匹配内点 ≥500、覆盖环带 360° 且俯仰分布均匀。否则 k1/k2 与 f 的耦合会导致过拟合。

### 3.7 验收标准

1. **重投影误差**：留出 20% 匹配做验证，角度中位误差 <0.05°（约 1.8 px at f≈2076），90 分位 <0.1°（约 3.6 px）；目标是接近 PR 的 0.55–2.2 px。
2. **残差方向**：残差不应有系统性径向/切向 pattern；若存在，说明 k 模型或主点仍偏。
3. **FOV/圆边界**：`r(100°)=3840±2 px`；`r(100°)` 不超过实测圆半径 4000 px；`d r/dθ>0` 全程。
4. **拼接目检**：生成 2048×1024 或 4096×2048 equirect，检查：
   - 重叠环（距两光轴 80°–100°）内无明显重影（目标 <2 px）；
   - 天顶/天底无裂缝、无黑边；
   - 水平线连续，没有“折线”；
   - 两镜头颜色/曝光过渡自然（可在缝线两侧做增益补偿）。
5. **与商业/官方结果对比**（若有）：用 SIFT 把自标定 equirect 与 DJI Studio / PanoVolo / PanoCool 输出对齐，检查中位配准误差 <2 px；若 >5 px，检查 master/slave 分配和 FOV 锚点。
6. **鲁棒性**：换 2–3 对同一飞行的 DNG 重复，f/cx/cy 应稳定在 ±1–2%（7680 域约 ±20–40 px）；若跳动很大，说明匹配环纹理不足或参数过多。

### 3.8 局限（必须明确）

- **只有相对旋转，没有绝对姿态/平移**：Kabsch 估计的是两镜头之间的旋转；XMP 的 `GimbalPitch=-13.90`、`FlightRoll=-4.20` 是飞行器/云台姿态，不能替代镜头间外参。镜头间有基线（几厘米），近物（<2–3 m）会产生视差，缝线应尽量放在远场景/无限远区域。
- **f 与 k1/k2 的耦合**：单对图、单环带匹配时，焦距和低阶径向项高度相关；FOV 200° 锚点解决了整体尺度，但不能完全消除形状简并。Tier A 固定高阶项是必要的。
- **FOV 的“200°”可能是标称值/圆角**：官方只写 FOV 200°，没有说明是水平、垂直还是对角；我们采用 PR 实测 `r(100°)=半宽` 作为工作假设。如果实际 DNG 有裁切/缩放（例如 2× binning 之外的 crop），需要按实测圆半径修正，不能盲信 3840。
- **镜头圆半径的测量依赖场景**：我们实测约 4000 px（黑角在 4100 px 外），但不同曝光/暗角/场景会改变阈值；建议用天空或均匀白墙拍摄专门校准帧，或在 raw 上以 `BlackLevel+200` 做阈值拟合圆。
- **SIFT 在鱼眼环上的失效模式**：天空/水面/雪地弱纹理、太阳眩光、近地杂物遮挡、上下镜头曝光差异大时匹配会很少；需要 DIS 光流、手动控制点或第二对图兜底。
- **DNG 解码依赖行对重组**：若换用 libraw/Adobe DNG SDK 等库，必须确认它们能正确处理 3840×15360 的 SOF3 tile；否则会得到错误尺寸/错误图像。建议在管线里加“raw 尺寸/预览相关性”自检。
- **工厂标定不可完全复现**：PR 的通用 k1..k5 来自 5 个片段，不能保证所有固件/批次；自标定的绝对精度通常低于工厂（工厂 0.55–2.2 px，自标定目标 1–3 px）。若同时有 `.OSV/.LRF`，优先从 `PanoDewarpParams` 读工厂值，再用 DNG 做微调。
- **白 DNG 固件 bug**：PanoVolo 通告的偶发全白 DNG 可能在 raw 上表现为过曝/异常；自标定流程要先做 raw 与预览的亮度一致性检查，异常文件直接跳过。

---

## 4. 给工程的落地建议（按优先级）

1. **先写正确的 DNG 读取器**：按 §1.3 的 `imagecodecs.ljpeg_decode` + `reshape(3840,2,7680).reshape(7680,7680)`；不要依赖 Pillow/libraw 的默认 IFD 解析。用 960×960 预览做相关性自检（正常 >0.8）。
2. **优先复用视频标定**：如果同一 flight 有 `.OSV`/`.LRF`，直接用 `PanoDewarpParams` 的 `2.5.4/2.5.3`（master/slave）标定；按 §2.1 把 3840 域 f/cx/cy ×2 到 7680。DNG 只做必要的微调（cx/cy/R），不要重新拟合全部 k。
3. **只有 DNG 时按 §3 的 Tier A 自标定**：用 PR #128 的通用 k1..k5 + p1/p2 作为固定镜头模型，优化 9 个参数（f_D,cx_D,cy_D,f_U,cx_U,cy_U,R）。先跑两种 master/slave 分配，选重投影误差小者（0.9 px vs 6–8 px 的判别非常明显）。
4. **FOV/圆半径双锚点**：`r(100°)=3840 px` 硬约束；`R_circle≈4000 px` 作为有效像场/单调性边界。不要假设圆边缘就是 100°。
5. **验收**：留出匹配验证 + 2048/4096 equirect 目检 + 与 PanoVolo/PanoCool/DJI Studio 任一结果对比；中位配准 >5 px 时优先检查 master/slave 和 f 尺度。

---

## 5. 参考链接汇总

**DNG/官方规格**

- DJI Avata 360 技术参数（FOV 200°、1/1.1" 双传感器、DNG 7680×3840）：<https://www.dji.com/cn/avata-360/specs>
- PanoVolo 全白 DNG 技术通告（Avata 360 固件 bug）：<https://www.panovolo.com/2026/08/13/technical-notice-white-dngs-captured-with-avata-360/>

**PR #128 / spirula-studio**

- PR：<https://github.com/harry7557558/spirula-studio/pull/128>
- `LensCalibration.h`：<https://github.com/harry7557558/spirula-studio/blob/master/src/sfm/core/LensCalibration.h#L56-L121>
- `Telemetry.cpp`（`djmd_lenses`）：<https://github.com/harry7557558/spirula-studio/blob/master/src/sfm/core/Telemetry.cpp#L1975-L2010>
- `imu-gps-for-sfm.md` §2.3：<https://github.com/harry7557558/spirula-studio/blob/master/docs/notes/imu-gps-for-sfm.md#L255-L293>
- 真实标定测试样例：<https://github.com/harry7557558/spirula-studio/blob/master/src/sfm/tests/sfm_lens_calib_test.cpp#L27-L50>

**DSPROPT/avata360-studio**

- 仓库：<https://github.com/DSPROPT/avata360-studio>
- `DjmdParser.cpp`：<https://github.com/DSPROPT/avata360-studio/blob/main/src/core/DjmdParser.cpp#L66-L121>
- `DjmdParser.h`：<https://github.com/DSPROPT/avata360-studio/blob/main/src/core/DjmdParser.h#L10-L30>

**zekepari/osv-to-pano**

- 仓库：<https://github.com/zekepari/osv-to-pano>
- `docs/native-pipeline.md`：<https://github.com/zekepari/osv-to-pano/blob/main/docs/native-pipeline.md>
- `docs/stitching-research.md`：<https://github.com/zekepari/osv-to-pano/blob/main/docs/stitching-research.md>
- `src/osv_pano/seam_strip.py`：<https://github.com/zekepari/osv-to-pano/blob/main/src/osv_pano/seam_strip.py>

**其他**

- wagatan/Avata360tool（空仓库）：<https://github.com/wagatan/Avata360tool>
- PanoCool Stitcher：<https://pano.cool/tools/stitcher>
- PanoCool 教程：<https://docs.pano.cool/how-to-stitch-dji-avata-360-photos-for-free-panocool-stitcher-guide>
- PanoVolo 1.12.0：<https://www.panovolo.com/2026/08/06/panovolo-1-12-0-released-with-dji-avata-360-support/>
- DJI 论坛 DNG 拼接教程：<https://bbs.dji.com/pro/detail?tid=713163>
- itaim18/avata360-viewer：<https://github.com/itaim18/avata360-viewer>

---

## 附：本文实测的可复现要点

- DNG 解析使用纯 Python `struct` 读取 IFD（IFD0 @8、SubIFD0 @752、SubIFD1 @566）；关键值：`DNGVersion` tag 50706、`CFAPattern` tag 33422、`BlackLevel` tag 50714、`WhiteLevel` tag 50717、`DNGPrivateData` tag 50740。
- raw tile 解码：`imagecodecs.ljpeg_decode(tile_bytes)` → `(3840,15360) uint16`；`reshape(3840,2,7680).reshape(7680,7680)`。
- 预览（SubIFD1）与 raw 的相关性：`raw[::8,::8]` 去黑电平后经 Gamma 与 960×960 预览计算归一化互相关，UP=0.956、DOWN=0.828（用于验证行对顺序）。
- 镜头圆半径：对行对重组后的 raw 以中心为原点做径向平均，`r≈4000 px` 处从有内容骤降到黑电平；`r≥4100 px` 的均值约等于 `BlackLevel`（4096）。
- 上述数值均来自 `sample_DOWN.DNG`/`_UP.DNG`，可用同一脚本对任意 Avata 360 DNG 重跑校验。

