# LinearRaw DNG 导出模块设计与验证笔记

> 模块：`avata360/dngwriter.py`（纯 Python，无 Adobe DNG SDK / libtiff / dnglab 依赖）
> 测试：`tests/test_dngwriter.py`
> 最后验证：2026-11-30，使用
> `C:\Users\wutong\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`

## 1. 模块目标与 API

本模块把内存中的**线性 RGB 16-bit 图像**写成 Adobe DNG 1.4 的 `LinearRaw` 文件，
供后续主程序（`avata360/project.py` 的 `export_dng`）调用。

```python
from avata360.dngwriter import write_linear_dng

result = write_linear_dng(
    path,                # 输出 .dng 路径
    rgb16,               # numpy uint16, shape=(H, W, 3), 0..65535, 线性 RGB
    metadata,            # dict, 见下
    preview_jpeg=None,   # 可选：调用方自行编码好的 8-bit JPEG bytes
)
```

`metadata` 支持的键：

- `make`, `model`, `unique_camera_model`
- `color_matrix1`, `color_matrix2`：3×3 嵌套序列或长度 9 的扁平序列；`None` 时用单位矩阵
- `as_shot_neutral`：3 个比值
- `calibration_illuminant1` / `calibration_illuminant2`：DNG/EXIF 光源代码
- `baseline_exposure`：float 或 `(num, den)`
- `software`, `datetime`（`datetime` 对象或字符串，自动规范为 `YYYY:MM:DD HH:MM:SS`）
- `orientation`：1..8
- `source_filename`：写入 `OriginalRawFileName` (50827)
- `camera_serial`：写入 `CameraSerialNumber` (50735)
- `xmp`：字符串或 bytes，且以 `<` 开头时写入 XMP tag 700
- `preview`: bool（默认 True；`preview=False` 可完全关闭预览）
- `preview_max_size`（默认 1024）、`preview_quality`（默认 90）

`preview_jpeg` 为 `project.py` 预留：传入 cv2 等编码好的 JPEG bytes 时直接使用；
为 `None` 时模块用 Pillow 从 `rgb16` 生成预览；生成/校验失败都不会影响主图。

返回 `DNGWriteResult`：`path, width, height, file_size, image_offset, image_bytes, preview_bytes, tag_list`。

## 2. 文件与偏移布局

### 2.1 整体布局

文件为 **little-endian TIFF**（`II`，magic 42，IFD0 偏移 = 8）。写入顺序：

```
0                        8
+------------------------+----------------------------------+
| TIFF header (8 bytes)  | IFD0: 主图 LinearRaw            |
+------------------------+----------------------------------+
| IFD0 外部值区（>4 字节的 tag 值）                              |
| 可选 SubIFD: 8-bit JPEG 预览 IFD + 外部值区                    |
| 可选 JPEG 预览字节                                             |
| 主图 strip：H × W × 3 × 2 bytes，RGB16 交错（row-major）       |
+----------------------------------------------------------------+
```

具体偏移公式（`N0`/`N1` 为对应 IFD 的 tag 数）：

```
T0 = 2 + 12*N0 + 4                         # IFD0 表大小
E0 = Σ align2(payload_len)  (payload_len > 4 的项)
IFD0_start = 8
IFD0_end   = 8 + T0 + E0
SubIFD_start = IFD0_end                     # 有预览时
T1 = 2 + 12*N1 + 4
E1 = Σ align2(payload_len)  (payload_len > 4 的项)
JPEG_offset = align2(SubIFD_start + T1 + E1)
Raw_offset  = align4(JPEG_offset + len(JPEG))   # 有预览
Raw_offset  = align4(IFD0_end)                  # 无预览
```

所有 IFD tag 按 tag id 升序排列；每个 entry 为 12 字节：
`tag:uint16, type:uint16, count:uint32, value_or_offset:uint32`。
值长度 ≤ 4 时内联；>4 时把值放在所在 IFD 表之后的外部值区，并保证 2 字节对齐。
`StripOffsets`、`SubIFDs`、`JPEG StripOffsets` 等偏移在布局完成后回填，没有残留占位符。

### 2.2 64×48 实际例子（默认含预览）

用测试输入（44 个 IFD0 tag、16 个预览 IFD tag、JPEG 914 bytes、相机序列号/源文件名齐全）：

| 区块 | 偏移/大小 |
|---|---:|
| TIFF header | 0 .. 7 |
| IFD0 | 8，长度 1008，结束于 1016 |
| SubIFD0（预览） | 1016，长度 276，结束于 1292 |
| JPEG 预览 | 1292，914 bytes，结束于 2206，补齐到 2208 |
| 主图 raw strip | 2208，18,432 bytes（64×48×3×2） |
| 文件总大小 | **20,640 bytes** |

无预览版本（43 个 IFD0 tag）：IFD0 长度 996，raw strip 位于 **1004**，文件总大小 **19,436 bytes**。

### 2.3 类型编码

| TIFF type | id | 编码 |
|---|---:|---|
| BYTE | 1 | 1 byte / 值 |
| ASCII | 2 | UTF-8 + NUL，count 含 NUL |
| SHORT | 3 | little-endian uint16 |
| LONG | 4 | little-endian uint32 |
| RATIONAL | 5 | 两个 uint32（num, den），den>0 |
| SRATIONAL | 10 | 两个 int32（num, den） |

`DNGVersion`、`DNGBackwardVersion` 是 4 个 BYTE 的数组，因此 count=4；
`ColorMatrix1/2` 是 9 个 SRATIONAL，count=9；`AsShotNeutral` 是 3 个 RATIONAL，count=3。
这正是本模块 `_encode_value` 显式处理的内容。

## 3. 最终 tag 列表

### 3.1 IFD0 —— 主图 LinearRaw

| tag | 名称 | 类型 | count | 值/说明 |
|---:|---|---|---:|---|
| 254 | NewSubfileType | LONG | 1 | 0（主图） |
| 256 | ImageWidth | LONG | 1 | W |
| 257 | ImageLength | LONG | 1 | H |
| 258 | BitsPerSample | SHORT | 3 | (16, 16, 16) |
| 259 | Compression | SHORT | 1 | 1（无压缩） |
| 262 | PhotometricInterpretation | SHORT | 1 | **34892（LinearRaw）** |
| 270 | ImageDescription | ASCII | n | `"{make} {model} LinearRaw"` |
| 271 | Make | ASCII | n | metadata.make |
| 272 | Model | ASCII | n | metadata.model |
| 273 | StripOffsets | LONG | 1 | raw strip 偏移 |
| 274 | Orientation | SHORT | 1 | metadata.orientation（1..8） |
| 277 | SamplesPerPixel | SHORT | 1 | 3 |
| 278 | RowsPerStrip | LONG | 1 | H（单 strip） |
| 279 | StripByteCounts | LONG | 1 | W×H×6 |
| 284 | PlanarConfiguration | SHORT | 1 | 1（交错） |
| 305 | Software | ASCII | n | metadata.software |
| 306 | DateTime | ASCII | 20 | `YYYY:MM:DD HH:MM:SS` |
| 330 | SubIFDs | LONG | 1 | 预览 SubIFD 偏移（仅当有预览） |
| 50706 | DNGVersion | BYTE | 4 | (1,4,0,0) |
| 50707 | DNGBackwardVersion | BYTE | 4 | (1,1,0,0) |
| 50708 | UniqueCameraModel | ASCII | n | metadata.unique_camera_model |
| 50713 | BlackLevelRepeatDim | SHORT | 2 | (1,1) |
| 50714 | BlackLevel | RATIONAL | 3 | (0,0,0) |
| 50717 | WhiteLevel | SHORT | 3 | (65535,65535,65535) |
| 50718 | DefaultScale | RATIONAL | 2 | (1,1) |
| 50719 | DefaultCropOrigin | RATIONAL | 2 | (0,0) |
| 50720 | DefaultCropSize | RATIONAL | 2 | (W,H) |
| 50721 | ColorMatrix1 | SRATIONAL | 9 | metadata.color_matrix1 |
| 50722 | ColorMatrix2 | SRATIONAL | 9 | metadata.color_matrix2 |
| 50727 | AnalogBalance | RATIONAL | 3 | (1,1,1) |
| 50728 | AsShotNeutral | RATIONAL | 3 | metadata.as_shot_neutral |
| 50730 | BaselineExposure | SRATIONAL | 1 | metadata.baseline_exposure |
| 50731 | BaselineNoise | RATIONAL | 1 | (1) |
| 50732 | BaselineSharpness | RATIONAL | 1 | (1) |
| 50734 | LinearResponseLimit | RATIONAL | 1 | (1) |
| 50735 | CameraSerialNumber | ASCII | n | 可选：metadata.camera_serial |
| 50778 | CalibrationIlluminant1 | SHORT | 1 | 17（Standard Light A） |
| 50779 | CalibrationIlluminant2 | SHORT | 1 | 21（D65） |
| 50780 | BestQualityScale | RATIONAL | 1 | (1) |
| 50827 | OriginalRawFileName | ASCII | n | 可选：metadata.source_filename |
| 50829 | ActiveArea | LONG | 4 | (0,0,H,W) |
| 50879 | ColorimetricReference | SHORT | 1 | 0（Scene referred） |
| 50936 | ProfileName | ASCII | 9 | `"Embedded"` |
| 50941 | ProfileEmbedPolicy | LONG | 1 | 0 |
| 700 | XMP | BYTE | n | 可选：metadata.xmp 为 XML 字符串/bytes 时 |

注：`CalibrationIlluminant` 是 DNG 的枚举，不是普通 EXIF LightSource 的简单照搬：
DNG 在 16 增加了 WarmWhiteFluorescent，所以 **17 = Standard Light A，21 = D65**
（见 [gamut-dng CalibrationIlluminant 文档](https://docs.rs/gamut-dng/latest/gamut_dng/values/enum.CalibrationIlluminant.html)）。
本模块默认：ColorMatrix1/CalibrationIlluminant1 = 17（Standard Light A），
ColorMatrix2/CalibrationIlluminant2 = 21（D65），与 DxO 参考文件一致。

### 3.2 SubIFD0 —— 8-bit JPEG 预览（可选）

| tag | 名称 | 类型 | count | 值 |
|---:|---|---|---:|---|
| 254 | NewSubfileType | LONG | 1 | 1（reduced-resolution） |
| 256 | ImageWidth | LONG | 1 | 预览宽 |
| 257 | ImageLength | LONG | 1 | 预览高 |
| 258 | BitsPerSample | SHORT | 3 | (8,8,8) |
| 259 | Compression | SHORT | 1 | 7（JPEG） |
| 262 | PhotometricInterpretation | SHORT | 1 | 6（YCbCr） |
| 273 | StripOffsets | LONG | 1 | JPEG 偏移 |
| 274 | Orientation | SHORT | 1 | metadata.orientation |
| 277 | SamplesPerPixel | SHORT | 1 | 3 |
| 278 | RowsPerStrip | LONG | 1 | 预览高 |
| 279 | StripByteCounts | LONG | 1 | JPEG 字节数 |
| 284 | PlanarConfiguration | SHORT | 1 | 1 |
| 529 | YCbCrCoefficients | RATIONAL | 3 | (0.299,0.587,0.114) |
| 530 | YCbCrSubSampling | SHORT | 2 | (1,1)（4:4:4） |
| 531 | YCbCrPositioning | SHORT | 1 | 2（co-sited） |
| 532 | ReferenceBlackWhite | RATIONAL | 6 | (0,255,128,255,128,255) |

预览生成策略：先从 16-bit 线性 RGB 下采样（避免大图内存峰值），
再查 `linear8 -> sRGB` LUT，Pillow 保存 quality=90、subsampling=0 的 JPEG。
Pillow 不可用、JPEG 编码失败或传入的 `preview_jpeg` 非法时，只记录 warning，
主 DNG 仍会写成（且不写 SubIFDs tag）。

## 4. 与 DxO LinearRaw DNG 的对比

参考文件：
`reference_linear.dng`
（35,074,638 bytes，little-endian，IFD0 = 8，用 `tools/dump_tiff.py` 检查）。

### 4.1 DxO 文件的实际结构

- **IFD0**（45 entries）：266×177、8-bit、Photometric=2（RGB）、Compression=1 的
  普通预览图；`NewSubfileType=1`；`SubIFDs=(17492, 22110)`。
- **SubIFD0 @ 17492**（18 entries）：4256×2832 LinearRaw 主图；
  Photometric=34892、BitsPerSample=(16,16,16)、SamplesPerPixel=3、
  PlanarConfiguration=1、Compression=7（lossless JPEG）；
  使用 tile：Tag 322 `TileWidth=160`、323 `TileLength=144`、
  324 `TileOffsets` count=540、325 `TileByteCounts` count=540；
  WhiteLevel=(65535,65535,65535)、DefaultScale=(1,1)、
  DefaultCropOrigin=(0,0)、DefaultCropSize=(4256,2832)、
  BestQualityScale=(1,1)、AntiAliasStrength=(1)。
- **SubIFD1 @ 22110**（15 entries）：4256×2832、8-bit JPEG YCbCr 预览；
  Compression=7、Photometric=6、StripOffsets=163620、StripByteCounts=895665，
  并带 529–532 的 YCbCr 参数。
- 核心 DNG tag：DNGVersion=(1,4,0,0)、DNGBackwardVersion=(1,1,0,0)、
  ColorMatrix1/2 均为 SRATIONAL count=9、AsShotNeutral RATIONAL count=3、
  BaselineExposure SRATIONAL count=1、BaselineNoise/BaselineSharpness/
  LinearResponseLimit 均为 RATIONAL count=1、CalibrationIlluminant1=17、
  CalibrationIlluminant2=21；带 DNGPrivateData (9562 bytes)、XMP 等。

### 4.2 本模块与 DxO 的差异

| 项目 | DxO 参考 DNG | 本模块 |
|---|---|---|
| IFD0 内容 | 266×177 RGB 预览（NewSubfileType=1） | **LinearRaw 主图**（NewSubfileType=0） |
| Raw 存放 | SubIFD0 | IFD0 |
| Raw 压缩 | Compression=7（lossless JPEG，SOF3） | **Compression=1（无压缩）** |
| Raw 组织 | 160×144 tiles，540 个 TileOffsets/TileByteCounts | 单个 Strip（RowsPerStrip=H） |
| Bits/Samples | 16×3 / 3 | 相同 |
| Photometric | 34892 | 相同 |
| WhiteLevel | (65535,65535,65535) | 相同 |
| BlackLevel | 未写（默认 0） | 显式 RATIONAL (0,0,0) |
| DefaultCropOrigin/Size | RATIONAL (0,0)/(4256,2832) | RATIONAL (0,0)/(W,H) |
| ActiveArea | 未写 | 显式 LONG (0,0,H,W) |
| ColorMatrix1/2 | SRATIONAL 9 / 9 | 相同类型，值由 metadata 提供 |
| AsShotNeutral | RATIONAL 3 | 相同 |
| CalibrationIlluminant1/2 | 17 / 21 | 17 / 21（默认） |
| 预览 | SubIFD1，8-bit JPEG YCbCr，4256×2832 | SubIFD0，8-bit JPEG YCbCr，≤1024 长边 |
| DNGPrivateData / MakerNote | 有 | 无（合成 DNG 不需要） |
| XMP | 有 | 可选（metadata 传入 XML 时写 tag 700） |

**取舍说明**：DxO 采用 lossless JPEG + tiles 是为了把 35MB 文件控制在可接受体积；
本模块按需求指定 `Compression=1`，优先保证“结构最简单、任何解码器都能读”，
代价是 7680×7680×3×2 ≈ **353MB** 的未压缩 raw 数据。
如果后续需要减小体积，可在保留本模块 tag 结构的前提下增加 lossless JPEG 分支。

## 5. 验证结果

### 5.1 单元测试

```text
> C:\Users\wutong\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe -m pytest tests/test_dngwriter.py -q
......                                                                   [100%]
6 passed in 0.13s
```

覆盖：
1. `test_write_and_rawpy_open`：64×48 渐变写出后 rawpy 打开；
   - `sizes.raw_width/height = 64/48`，`sizes.width/height = 64/48`
   - `raw_image.shape = (48,64,4)`，dtype=uint16；前 3 通道与输入差值最大 0
   - `postprocess(gamma=(1,1), output_color=raw, user_wb=[1,1,1,1])` 与输入一致（≤2）
   - `extract_thumb()` 返回 JPEG
2. `test_tiff_tags_offsets_and_preview`：自写 TIFF parser 逐 tag 检查
   `ImageWidth/Length`、`BitsPerSample`、`Compression`、`Photometric`、
   `StripOffsets/ByteCounts`、`WhiteLevel`、`BlackLevel`、`DefaultCropOrigin/Size`、
   `ActiveArea`、`DNGVersion`、`DNGBackwardVersion`、`ColorMatrix1/2`、
   `AsShotNeutral`、`CalibrationIlluminant1/2`、`BaselineExposure` 等；
   并逐字节比较 raw strip 与输入数组，确认未压缩数据一致。
3. `test_external_preview_jpeg`：模拟 `project.py` 传入 cv2 JPEG，验证 SubIFD 使用该 JPEG。
4. `test_write_without_preview` / `test_preview_failure_is_non_fatal`：
   无预览、预览抛异常时主文件仍可被 rawpy 打开。
5. `test_input_validation`：错误 dtype/shape/orientation 抛异常，`write_dng` 别名可用。

### 5.2 rawpy / LibRaw 结果

64×48 渐变：

```
sizes: ImageSizes(raw_height=48, raw_width=64, height=48, width=64, ...)
raw_image: (48, 64, 4) uint16
color_desc: b'RGBG', num_colors=3
white_level: 65535, black_level_per_channel: [0,0,0,0]
raw_image[:, :, :3] - input: min=max=0（逐像素完全一致）
```

即 LibRaw 把 LinearRaw DNG 解码回原始 16-bit 样本，没有丢值。

### 5.3 Adobe 实际打开验证（本机）

本机安装：
- **Adobe Photoshop 2020 21.2** + **Camera Raw 18.0**（`C:\Program Files\Common Files\Adobe\Plug-Ins\CC\File Formats\Camera Raw.8bi`）
- **Adobe Lightroom Classic 13.2**（`C:\安装\Adobe\Adobe Lightroom Classic\Lightroom.exe`）

使用本模块生成的 640×480 渐变 DNG `avata360_gradient.dng` 实际验证：

- **Camera Raw 18.0**：从 Photoshop 打开该文件，Camera Raw 窗口标题显示
  `avata360_gradient.dng - DJI Avata 360 LinearRaw`，底部状态显示
  `Display P3 - 16 位 - 640 x 480 (0.3MP) - 300 ppi`，缩略图正常显示渐变。
- **Lightroom Classic 13.2**：用临时复制的 `Lightroom Catalog-v13-2.lrcat`
  （不触碰用户原 catalog）导入该 DNG：
  - 库模块显示 1 张照片 `avata360_gradient.dng`，缩略图为正确渐变；
  - 元数据面板显示文件夹 `avata360_dng_test`、尺寸 `640 x 480`；
  - 切换“修改照片”模块后，主视图完整渲染该渐变图像。

> 说明：Lightroom 启动时若工作目录含中文（`C:\安装\...`）会报
> “Lightroom Classic 无法打开此目录”；把工作目录设为 `C:\` 后用
> `-catalog <临时 catalog>` 启动即可，该错误与本 DNG 无关。

## 6. Lightroom / Camera Raw 兼容性依据

1. **规范层面**
   - Adobe DNG 1.4.0.0 规范（[PDF](https://www.kronometric.org/phot/processing/DNG/dng_spec_1.4.0.0.pdf)）
     定义的 `LinearRaw` 主图要求：`PhotometricInterpretation=34892`、
     `SamplesPerPixel=3`、每样本 BitsPerSample、`Compression`、
     `DNGVersion`、`UniqueCameraModel`、`ColorMatrix1/2`、`AsShotNeutral`、
     `CalibrationIlluminant1/2`、`WhiteLevel`、`DefaultCropOrigin/Size`、
     `ActiveArea` 等。本模块的输出逐项满足。
   - 本模块使用 DNG 1.4 版本号，但按任务要求 `DNGBackwardVersion=(1,1,0,0)`；
     DxO 参考文件同样使用 `DNGVersion=1.4.0.0` + `DNGBackwardVersion=1.1.0.0`
     并包含 LinearRaw 子图。现代 Lightroom / ACR 以 DNGVersion 和主图
     NewSubfileType/Photometric 识别主图，实际打开验证已通过。
2. **参考实现层面**
   - DxO PureRAW 生成的该 LinearRaw DNG 是已确认能在 Lightroom/ACR 中打开的真实文件。
     本模块的 DNGVersion、DNGBackwardVersion、Photometric、Bits/Samples、
     WhiteLevel、DefaultCrop、ColorMatrix 类型与 CalibrationIlluminant 取值均与其对齐；
     只是按需求把主图放在 IFD0 且使用无压缩 strip，这是 DNG 1.4 明确允许的组合。
3. **独立解码器层面**
   - rawpy 0.28.0（LibRaw）能完整解码并还原 16-bit 样本；这是除 Adobe 之外的独立实现，
     可作为容器/字段正确性的交叉验证。
4. **Adobe 实际验证层面**
   - 见上一节：Photoshop 2020 + Camera Raw 18.0 和 Lightroom Classic 13.2
     均实际打开并渲染了本模块生成的文件（640×480 测试图）。

## 7. 已知限制与建议

- **单 strip**：当前 `RowsPerStrip=H`，一个未压缩 strip。7680×7680×3×2=353MB，
  在 TIFF LONG 范围内；若主程序需要更低内存峰值，可改为多 strip（本模块预留了
  偏移回填逻辑，但当前只写单 strip）。
- **无压缩**：`Compression=1` 文件比 DxO 的 lossless JPEG 大；如体积成为问题，
  可后续增加 SOF3 lossless JPEG / tiles 分支，但 DNG tag 骨架不需要改变。
- **预览**：默认从 `rgb16` 生成 sRGB JPEG；主程序 `project.py` 已经传入 cv2 编码的
  `preview_jpeg` 时优先使用它。
- **DNGBackwardVersion=1.1.0.0**：这是按任务和 DxO 参考设定；如果要求严格满足
  “LinearRaw 在 IFD0”这一布局，理论上应写 1.3.0.0+。Lightroom/ACR 13.x/18.x
  已实测可读；若以后要兼容更老的 DNG 1.1 阅读器，建议把 IFD0 改为标准 RGB 预览、
  raw 放 SubIFD（即 DxO 的结构）。
- **Extras**：未写 DNGPrivateData/MakerNote/OpcodeList；对合成的线性 RGB 数据不需要。
  如后续需要把来源 DJI DNG 的 XMP/元数据原样保留，可通过 `metadata["xmp"]` 写入 XMP tag。

## 8. 快速复现命令

```powershell
$py = 'C:\Users\wutong\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
& $py -m pytest '<project-root>\tests\test_dngwriter.py' -q

# 生成示例（在 Python 中）
# import sys; sys.path.insert(0, r'<project-root>')
# from avata360.dngwriter import write_linear_dng
# write_linear_dng('out.dng', rgb16, metadata)
```

## 9. 本项目的扩展（2026-11-30）

- 在 dngwriter.py 中额外支持可选 metadata['profile_tone_curve']：写出 DNG tag 50940（ProfileToneCurve，FLOAT×256），用于把 DJI 源 DNG 的相机内置 tone curve 原样带进导出的 LinearRaw DNG。该 tag 只是相机 profile 的一部分，不会把曲线烘焙进像素；Lightroom/ACR 可据此得到更接近相机 JPEG 的默认显示。
- project.py 的导出元数据会从源 DNG 的 IFD0 读取并传入该曲线（以及 ColorMatrix1/2、AsShotNeutral、BaselineExposure、XMP）。

