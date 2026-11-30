# 第三步：软件实现与验证说明

## 1. 实现目标对照

| 用户要求 | 实现 |
|---|---|
| ① 对该 RAW 照片 up/down 合并，消除缝隙，并对齐 | `avata360/calibrate.py` 自动标定 + `avata360/stitch.py` 球面投影/接缝羽化；GUI 提供「自动标定（消除接缝）」 |
| ② 预览（去马赛克）和元数据查看，自由选择画幅、视场角、旋转角裁切 | `avata360/app.py` PySide6 GUI：左侧完整 DNG 元数据树；中间实时裁切预览；右侧画幅/FOV/yaw/pitch/roll 控件 |
| ③ 裁切后的 2D 照片重新封装为 DNG，LR/PS 可打开，与原本区域 raw 数据一致，不得 raw→jpg→raw | `avata360/dngwriter.py` 纯 Python 写 Adobe DNG 1.4 **LinearRaw**（34892），16-bit 3 通道无压缩；像素来自原始 16-bit Bayer 去马赛克后的线性相机 RGB，保留 ColorMatrix/AsShotNeutral/BaselineExposure/ProfileToneCurve |

## 2. 模块结构

```
avata360/
├─ dng.py         TIFF/DNG 解析：IFD/SubIFD/EXIF/GPS、CFA、黑白电平、XMP、预览、
│                 rawpy 读取（含 DJI 行对打包 DNG 的处理）
├─ dngwriter.py   纯 Python TIFF/DNG 写入：IFD0 主图 + SubIFD0 JPEG 预览；
│                 支持 ColorMatrix1/2、AsShotNeutral、CalibrationIlluminant、
│                 BaselineExposure、ProfileToneCurve、XMP
├─ model.py       FisheyeModel（equisolid + aθ³ + bθ⁵）、Calibration（R/level）
├─ calibrate.py   SIFT + Kabsch + least_squares（固定镜头形状，拟合 f/cx/cy/R）
├─ stitch.py      等距柱状投影、rectilinear 裁切、按角度羽化、ROI 分块渲染
├─ project.py     双 DNG 配对、预览缓存、增益估计、导出编排
├─ library.py      多图胶片栏数据模型、DNG 配对扫描、960 缩略图提取
├─ app.py         PySide6 GUI（多图胶片栏 / 单图多裁切 / 批量导出）
└─ cli.py         命令行：inspect / calibrate / stitch / export
```

## 3. 关键实现细节

### 3.1 读取与去马赛克

- 通过 rawpy/LibRaw 读取 DJI DNG；LibRaw 能正确处理该文件的 15360×3840 SOF3
  行对打包，返回 7680×7680 的 16-bit CFA。
- 预览：`raw.postprocess(half_size=True, use_camera_wb=True, output_bps=8)`；
  再按内嵌 960×960 JPEG 的中位亮度做显示用色调匹配（仅显示）。
- 导出：`raw.postprocess(half_size=False, output_color=rawpy.ColorSpace.raw,
  output_bps=16, gamma=(1,1), no_auto_bright=True, user_wb=[1,1,1,1])`，得到
  未白平衡的相机 native 线性 RGB；再由 DNG 的 ColorMatrix/AsShotNeutral 解释。

### 3.2 标定与拼接

- 重叠环 SIFT 匹配（约 80°–100°，1320+ 匹配点）。
- Kabsch 求相对旋转初值；联合优化每镜头 `cx,cy,f` + 相对旋转 `R`；镜头径向形状
  `a,b` 固定为 Avata360 通用先验，避免单环带过拟合。
- 投影：`r(θ)=2f·sin(θ/2)+aθ³+bθ⁵`；球面 world 坐标由 DOWN 相机定义，
  UP 相机经 `B_up = B_down·Rᵀ` 对齐。
- 接缝：按 `θ_down − θ_up` 的 sigmoid 权重羽化；重叠区宽约 10–20°，默认羽化 3°。

### 3.3 预览性能、水平校正与导出尺寸

- 交互预览使用 960/1600 px 两级缓存，拖动时低分辨率快速重绘，松开后高分辨率重绘；
  不依赖 GPU。
- 右侧「全景水平校正」pitch/roll 旋转整个全景世界坐标，裁剪预览和全景预览同源；
  「重置水平校正」只是把偏移归零，不是自动地平线检测。
- 导出对话框同时可编辑宽度和高度；默认宽度按约 45 px/° 推荐，并显示 px/° 与 MP；
  支持「浏览…」自定义输出位置，也支持点击全景预览定位裁切中心。

### 3.4 导出 DNG

- 输出 IFD0：`ImageWidth/Height`、`BitsPerSample=(16,16,16)`、
  `Compression=1`、`PhotometricInterpretation=34892`、`SamplesPerPixel=3`、
  `PlanarConfiguration=1`、`WhiteLevel=(65535,65535,65535)`、`BlackLevel=0`、
  `DefaultCropOrigin/Size`、`ActiveArea`、`DNGVersion=(1,4,0,0)`；
- 色彩标签：`ColorMatrix1/2`（源 DNG 原值）、`AsShotNeutral`（源）、
  `CalibrationIlluminant1=17 / 2=21`、`BaselineExposure=2`、`ProfileToneCurve`
  （源 DNG 的 256 点曲线）；
- 可选 SubIFD0 JPEG 预览（8-bit YCbCr，仅缩略图用）。
- 单次导出：4096×2304 约 57 MB（16-bit 3 通道未压缩），全流程约 30–60 秒。

## 4. 验证记录

- `python -m pytest tests/ -q` → **6 passed**（DNG writer 标签/像素往返/rawpy 读取）。
- Photoshop 2020 + Camera Raw 18.0：成功打开 `test_export3.dng`
  （1024×576，LinearRaw，16-bit；Camera Raw 状态栏显示 8-bit 预览是因为
  Camera Raw 显示精度，源数据为 16-bit）。
- 4096×2304 样张 `sample_crop_4096.dng`
  已生成（57,101,352 B），可直接用 Lightroom / Photoshop 打开验证。
- 自动标定：1368 匹配点，p50=0.38 px / p90=1.07 px（1920 工作分辨率）。
- 全景预览：2048×1024 无未覆盖像素；视觉无明显接缝/重影。

## 5. 使用方法

见根目录 [README.md](../README.md) 与 [docs/使用说明.md](使用说明.md)。

## 6. 已知限制

- 单对 DNG 只有一个重叠环，焦距与径向形状的绝对精度有限；本软件用通用镜头形状
  固定 a,b，只拟合每台镜头的 f/cx/cy/R，牺牲少量畸变自由度换取稳定性。
- 两镜头存在基线视差，极近物体（<1–2 m）在接缝处可能有轻微错位。
- 导出为无压缩 16-bit，文件较大；这是为了保证 RAW 数据不经过二次压缩。
