# Avata360 Studio

> 把 DJI Avata 360 无人机拍出的 `*_DOWN.DNG` + `*_UP.DNG` 两张大疆双鱼眼 RAW，
> 自动对齐/拼接、实时去马赛克预览、任意 FOV/画幅裁切，并重新封装为
> **Lightroom / Photoshop Camera Raw 可直接打开的 16-bit LinearRaw DNG**。
>
> 不需要 DJI Studio；不是“RAW 转 JPG 再转 DNG”的假 RAW。

---

## 1. 这个项目解决什么问题

DJI Avata 360 的“全景 RAW”不是一张图，而是两个文件：

- `..._DOWN.DNG`：向下镜头，7680×7680、16-bit、CFA RAW；
- `..._UP.DNG`：向上镜头，7680×7680、16-bit、CFA RAW。

DJI Studio 不能直接导入这两个原始 DNG 做后期。本软件补上了这条链路：

1. 自动识别并配对 UP/DOWN；
2. 用镜头模型把两张 200° 鱼眼图投影到同一球面，重叠环自动对齐、接缝羽化；
3. 在去马赛克预览上自由选择 FOV、yaw/pitch/roll、画幅比例；
4. 直接对原始 16-bit RAW 采样，输出 LR/PS 可打开的 LinearRaw DNG；
5. 支持多组照片胶片栏、单张全景多裁切 demo、批量导出。

---

## 2. 实际效果（本机样本）

- 自动标定：**1368 个匹配点，重投影残差 p50≈0.38 px / p90≈1.07 px**（1920 工作分辨率）；
- 4096×2304 裁切 DNG 导出：约 57 MB（16-bit 未压缩），全流程约 30–60 秒；
- Photoshop 2020 + Camera Raw 18.0 已实际打开导出的 DNG；
- Lightroom Classic 13.2 已导入同 writer 生成的测试 DNG。

---

## 3. 快速开始

### 3.1 普通用户：直接运行 exe

解压发布包，双击：

```
Avata360Studio\Avata360Studio.exe
```

无需安装 Python。首次打开照片时等待 10–20 秒解码两张 7680×7680 预览属正常。

### 3.2 从源码运行

需要 Python 3.10+（Windows 10/11 x64）：

```bat
python -m pip install -r requirements.txt
python -m avata360.app
```

或双击：

```
启动 Avata360 Studio.bat
```

> Windows 可能提示“未知发布者/安全警告”，这是本地未签名启动脚本，点“运行”即可。

### 3.3 打开照片

1. 点「导入照片…（可多选）」，选择 `..._DOWN.DNG` 或 `..._UP.DNG`（会自动找同目录另一张）；
2. 或点「导入文件夹…」扫描整个目录；
3. 底部「照片胶片栏」出现缩略图，点缩略图切换照片；
4. 每张照片的 FOV / yaw / pitch / roll / 画幅会分别保存。

### 3.4 构图与查看

- 中间「裁切预览」：拖动 = 改变视角，滚轮 = 改变 FOV，`Shift+拖动` = 旋转；
- 右侧可精确输入：画幅比例、水平 FOV、yaw、pitch、roll、接缝羽化、预览曝光；
- 「全景预览」页点击画面可直接定位到该方向；
- 「自动标定（消除接缝）」会针对本组照片重新标定并缓存。

### 3.5 单张全景做多个裁切 demo

调好一个构图后点「复制当前裁切」，胶片栏新增一个 `_crop2` 副本。每个副本可以独立
改角度/FOV/画幅；最后勾选所有副本，点「批量导出…」一次生成多个 DNG。

副本只是内存里的虚拟裁切，不复制源 DNG、不增加源文件体积。

### 3.6 导出 DNG

- 「导出当前 DNG…」：单个裁切；
- 「导出全景 DNG…」：2:1 等距柱状全景；
- 「批量导出…」：勾选的多个项目/多个裁切副本一次导出。

导出对话框支持：

- 输出宽度、输出高度、锁定画幅比例；
- **按 FOV + px/° 自动计算尺寸**：例如 FOV=100°、px/°=30、画幅 3:2 → 3000×2000；
- 默认按镜头中心约 42 px/°（接近 1:1 采样）；
- 自定义输出文件夹/文件名（「浏览…」）。

---

## 4. 输出 DNG 为什么是真 RAW

几何裁切/旋转必然要对像素做重采样，无法逐字节保持原始 Bayer。本软件输出的是 Adobe
DNG 1.4 的 **LinearRaw**：

- `PhotometricInterpretation = 34892`（LinearRaw）
- 3 通道、16-bit、无压缩（`Compression=1`）
- 像素值来自原始 16-bit Bayer 去马赛克后的**线性相机 RGB**，不是 sRGB 8-bit；
- 写入源 DNG 的 `ColorMatrix1/2`、`AsShotNeutral`、`CalibrationIlluminant1/2`、
  `BaselineExposure`、`ProfileToneCurve`；
- 没有 JPEG 编码、没有 8-bit 量化、没有把显示 tone curve 烘焙进像素。

这和 DxO PureRAW / Adobe DNG Converter 输出的线性 DNG 属于同一类，是真正的 RAW
再封装。

> **关于 DxO PureRAW / Lightroom AI 去杂色**：默认的 LinearRaw DNG 已经去马赛克，
> DxO PureRAW 官方明确不支持 Linear DNG；Lightroom 的“去杂色（AI Denoise）”也主要
> 针对 Bayer/CFA 原始马赛克。若你需要给 LR AI 去杂色使用，可在导出对话框勾选
> **“Bayer CFA DNG（兼容 LR AI 去杂色）”**——软件会把渲染结果重马赛克为 RGGB
> 单通道 CFA DNG。注意这与原始 Bayer 数据不是逐像素等价；DxO PureRAW 还要求相机/
> 镜头在支持列表中，Avata360 目前不能保证被 DxO 识别。

---

## 5. 技术要点

- 两个 DNG 都是单镜头原始 RAW：7680×7680、16-bit、Lossless JPEG（SOF3）；
  DOWN CFA=`GBRG`、UP CFA=`GRBG`；BlackLevel=4096、WhiteLevel=62400。
- DNG 内没有可用镜头几何标定；工厂标定在 `.OSV/.LRF` 的 `djmd PanoDewarpParams` 中
  （Kannala-Brandt 5 项 + p1/p2，3840×3840 域）。
- 本软件采用 equisolid + 多项式模型 `r(θ)=2f·sin(θ/2)+aθ³+bθ⁵`，在 80°–100° 重叠环
  SIFT 匹配、Kabsch 求相对旋转、联合优化 `f/cx/cy/R`。
- 预览采用 960/1600 两级缓存，拖动低延迟，松手高分辨率重绘；CPU 即可，不需要 GPU。

更详细的技术分析：

- [第一步：DNG 封装分析](docs/step1_DNG分析报告.md)
- [第二步：GitHub 调研摘要](docs/step2_GitHub调研摘要.md)
- [第三步：软件实现与验证](docs/step3_软件实现与验证.md)
- [完整使用说明](docs/使用说明.md)
- [给 AI 开发者的工程说明](AI_README.md)

---

## 6. 项目结构

```
avata360/
  dng.py        TIFF/DNG 元数据解析、内嵌预览提取、rawpy 读取
  dngwriter.py  纯 Python DNG 1.4 LinearRaw 写入器
  model.py      鱼眼模型与标定数据结构
  calibrate.py  SIFT + Kabsch + 联合优化
  stitch.py     球面投影、接缝融合、裁切渲染
  project.py    双镜头项目对象、导出编排
  library.py    胶片栏数据模型、文件夹扫描
  app.py        PySide6 GUI
  cli.py        命令行
profiles/       内置标定参数
docs/           技术报告与使用说明
tests/          DNG writer 单元测试
```

---

## 7. 限制

- 单对 DNG 只有一个重叠环，无法完全解耦 f 与径向畸变；当前只拟合每镜头 f/cx/cy/R。
- 两镜头基线视差：极近物体（<1–2 m）接缝处可能有轻微错位。
- 导出为无压缩 16-bit，4K 裁切约 30–60 MB；这是为了保证 RAW 数据不二次压缩。
- 真实 DNG 样本未包含在仓库中（体积与隐私），需要用户自备。

---

## 8. 开发与测试

```powershell
python -m pytest tests -q
python -m avata360.cli inspect sample_DOWN.DNG
python -m avata360.cli calibrate sample_DOWN.DNG
python -m avata360.cli export sample_DOWN.DNG --out crop.dng --width 1024 --height 576
```

详见 [AI_README.md](AI_README.md)。

---

## 9. License

MIT License. 见 [LICENSE](LICENSE)。
