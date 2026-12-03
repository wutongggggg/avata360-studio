# AI_README — 给后续 AI 开发者的工程说明

本文件面向“继续修改这个项目的 AI 编程助手”。请先读本文件，再读 `README.md`、`docs/` 和 `avata360/` 源码。

## 0. 项目一句话

`Avata360 Studio` 是一个 Windows 桌面工具：把 DJI Avata 360 无人机拍出的
`*_DOWN.DNG` + `*_UP.DNG` 两张大疆双鱼眼 RAW，自动对齐/拼接，提供去马赛克预览和
自由 FOV/画幅裁切，并把裁切结果重新封装为 Lightroom / Photoshop Camera Raw 可打开的
16-bit **LinearRaw DNG**。

**不要把它改成“RAW → JPG → DNG”**。项目的核心价值就是保留原始 16-bit 线性 RAW 数据。

## 1. 运行环境

- Windows 10/11 x64
- Python 3.10+（当前开发机使用 DSH 自带 Python）
- 依赖见 `requirements.txt`：
  - `numpy`, `opencv-python-headless`, `rawpy`, `scipy`
  - `PySide6-Essentials`（GUI）
  - `Pillow`, `imagecodecs`（预览/兼容工具）
- 测试：
  ```powershell
  python -m pytest tests -q
  ```
- 启动：
  ```powershell
  python -m avata360.app
  ```
  或双击 `启动 Avata360 Studio.bat`。

## 2. 目录与模块职责

```
avata360/
├─ __init__.py       版本号
├─ dng.py            TIFF/DNG 解析、元数据、内嵌 JPEG 预览、rawpy 读取
├─ dngwriter.py      纯 Python TIFF/DNG 1.4 LinearRaw 写入器
├─ model.py          FisheyeModel（equisolid + aθ³ + bθ⁵）与 Calibration
├─ calibrate.py      SIFT 重叠环匹配 + Kabsch + least_squares 自标定
├─ stitch.py         球面投影、等距柱状全景、rectilinear 裁切、接缝羽化
├─ project.py        AvataProject：双 DNG 配对、预览缓存、导出编排
├─ library.py        胶片栏数据模型、文件夹扫描、960 缩略图提取
├─ app.py            PySide6 GUI（胶片栏/单图多裁切/批量导出）
└─ cli.py            命令行
profiles/
└─ avata360_default.json  内置 Avata360 通用标定参数
docs/                      中文技术分析、使用说明、验证记录
tests/test_dngwriter.py    DNG writer 单元测试
```

## 3. 输入数据事实（非常重要）

每个 Avata360 DNG 是**单镜头** 7680×7680 RAW，不是拼接好的全景：

- TIFF/DNG 1.4，little-endian；
- SubIFD0 主图：`PhotometricInterpretation=32803`（CFA）、`BitsPerSample=16`、
  `Compression=7`（Lossless JPEG，SOF3，16-bit）；
- DOWN CFA=`GBRG`，UP CFA=`GRBG`；
- `BlackLevel=4096`，`WhiteLevel=62400`；
- raw JPEG 的 SOF 尺寸实际为 **15360×3840**，按行对打包：
  `planar.reshape(3840,2,7680).reshape(7680,7680)` 得到 7680×7680；LibRaw/rawpy 会自动处理；
- DNG 内**没有**可用镜头几何标定（`DNGPrivateData` 是 AE/AWB/AF 调试数据；MakerNote 是流水线 protobuf）；
- 工厂标定只存在于 DJI `.OSV/.LRF` 视频的 `djmd PanoDewarpParams`（Kannala-Brandt 5 项）。

详细论证见 `docs/step1_DNG分析报告.md`。

## 4. 关键算法与数据流

### 4.1 标定

模型：

```text
r(θ) = 2·f·sin(θ/2) + a·θ³ + b·θ⁵      （像素）
```

- `f` 是 equisolid 焦距；`a,b` 是额外多项式修正；
- 默认 `profiles/avata360_default.json` 来自真实样本拟合；
- `calibrate.py` 流程：
  1. 读取两边 3840 preview，缩到 1920 做 SIFT；
  2. 80°–100° 外环匹配（ratio test）；
  3. Kabsch 估 `R_down_to_up`；
  4. `scipy.optimize.least_squares(loss='soft_l1')` 优化每镜头 `cx,cy,f` + `R`；
     默认固定 `a,b` 形状，避免单环带过拟合；可选 `fit_distortion=True`；
  5. 结果缓存到 `profiles/cache/<SN_DOWN>__<SN_UP>.json`（公开仓库/发布包不要带 cache）。

### 4.2 世界坐标与投影

- 世界：X 东、Y 北、Z 上；
- DOWN 相机定义参考：`B_down = diag(1,-1,-1)`（相机 z 轴→世界 -Z）；
- UP：`B_up = B_down @ R_down_to_up.T`；
- 全景使用 `Calibration.world_rotation()`（level pitch/roll）旋转世界方向；
- 裁切渲染时，显示方向需先乘 `level_R` 的逆变换（代码中 `dirs @ level_R`，行向量约定）再进入相机。

### 4.3 拼接

`stitch_equirect()`：

- 输出等距柱状全景；
- 两个镜头分别投影，按 `theta_other - theta_self` 的 sigmoid 权重羽化；
- `feather_deg` 默认 3°；
- 双镜头增益由 `estimate_gains()` 在重叠区鲁棒估计。

`render_crop()` / `render_crop_tiled()`：

- 用户给 `hfov, yaw, pitch, roll`；
- 生成 rectilinear 输出相机光线；
- 直接对原始 full-res 去马赛克 RGB 采样（不是先拼全景再裁）；
- 输出 dtype 与输入一致（uint8 预览 / uint16 导出）。

### 4.4 导出 DNG

`dngwriter.write_linear_dng()`：

- DNG 1.4、`PhotometricInterpretation=34892`（LinearRaw）；
- IFD0 主图：`SamplesPerPixel=3`、`BitsPerSample=(16,16,16)`、`Compression=1`、
  `PlanarConfiguration=1`、`BlackLevel=0`、`WhiteLevel=65535`；
- 写入源 DNG 的 `ColorMatrix1/2`、`AsShotNeutral`、`CalibrationIlluminant1/2`、
  `BaselineExposure`、`ProfileToneCurve`、XMP；
- 可选 SubIFD0 JPEG 预览（只用于缩略图，不影响 RAW 像素）；
- 像素数据是 rawpy `output_color=raw` + `user_wb=[1,1,1,1]` 的线性相机 RGB；
  **绝不能先做 gamma/对比度/JPEG 再写回**。

### 4.4.1 Bayer CFA DNG 兼容模式

`project.export_dng(..., bayer_compat=True)` 会把渲染出的 RGB 重马赛克为 RGGB
单通道 CFA DNG，调用 `dngwriter.write_bayer_dng()`。该模式是给拒绝 LinearRaw 的
RAW 降噪器（例如 Lightroom AI Denoise）准备的；它不是原始 Bayer 数据，且 DxO
PureRAW 仍要求相机/镜头模块支持。默认必须保持 `bayer_compat=False`。

## 5. 必须维护的不变量

1. `project.export_dng()` 必须使用 `DNGFile.read_linear(half_size=False)`（不是 `read_srgb`）作为像素源。
2. `DNGFile.read_linear()` 的 `user_wb=[1,1,1,1]` 不能删；否则 DNG 会被“二次白平衡”，Lightroom 里会偏色。
3. `dngwriter` 的 `PhotometricInterpretation` 必须是 34892，`Compression=1` 或实现无损 JPEG 时保持 16-bit。
4. 不要把 `docs/screenshot_*`、`profiles/cache`、真实 GPS/序列号提交到公开仓库。
5. 修改 `dng.py` 的 TIFF 解析时注意 `IFD.get()` 返回 list；用 `IFD.scalar()` 取单值。
6. `PhotoItem.key` 必须按 item 唯一（同源可多裁切副本），`source_key` 按源 DNG 去重。
7. 批量导出每个 item 使用各自 `params`，不要把当前 UI 参数套给所有 item。

## 6. GUI 结构

`MainWindow`：

- `self.items: list[PhotoItem]`：胶片栏全部项目（同一源可有多个裁切副本）；
- `self.current_item` / `current_index`：当前编辑项；
- `apply_project()`：加载当前项的 AvataProject + 标定 + 全景缓存；
- `apply_item_params()`：把 item.params 应用到控件；
- `save_current_params()`：切换/导出前保存；
- `duplicate_current_crop()`：复制当前裁切为虚拟副本（不复制 DNG，不占源文件体积）；
- `batch_export()`：勾选项批量循环 `export_dng()`。

新增功能时优先在 `AvataProject` / `stitch.py` 加 API，GUI 只做编排，不要让 GUI 直接写 DNG。

## 7. 测试与验证

```powershell
python -m pytest tests -q          # 6 passed
python -m avata360.cli inspect sample_DOWN.DNG
python -m avata360.cli calibrate sample_DOWN.DNG
python -m avata360.cli export sample_DOWN.DNG --out crop.dng --width 1024 --height 576
```

`tests/test_dngwriter.py` 验证：

- DNG 标签完整；
- rawpy 能打开；
- 像素值 round-trip 误差 ≤2；
- 无/有 JPEG 预览两种路径。

真实 Avata360 DNG 样本不进仓库（体积与隐私），测试需要用户自备。

## 8. 已知限制 / 可扩展方向

- 单对 DNG 只有 80°–100° 重叠环，无法完全解耦 f 与径向畸变；当前固定 `a,b` 只拟合 `f,cx,cy,R`。若接入 OSV 工厂标定，可直接加载 `PanoDewarpParams`。
- 两镜头基线视差：极近物体（<1–2 m）接缝可能重影。
- 预览是 CPU（OpenCV）；可做 GPU/OpenGL 纹理预览，但当前 960–1600 两级缓存已够用。
- DNG 导出无压缩，4K 裁切约 30–60 MB；可增加 lossless JPEG tile（保持 SOF3 16-bit）。
- 批量导出是串行；可加多进程/GPU 批处理。
- `imagecodecs` 目前只作为外部调研依赖，不在主流程强制使用。

## 9. 打包与发布

```powershell
# 源码包（推荐给会 Python 的 AI/开发用户）
python -m pip install -r requirements.txt
python -m avata360.app

# 运行测试
python -m pytest tests -q
```

发布前务必：

- 删除 `profiles/cache/`（含真实序列号）；
- 不提交 `docs/screenshot_*`、真实 DNG、`docs/*metadata.txt`；
- 检查 `README.md` 不包含个人路径/姓名/电话/GPS；
- 如果做 exe，用 PyInstaller 并确认 `avata360/profiles` 数据文件路径能在 `_internal` 下找到（可改 `project.PROFILE_DIR` 使用 `sys._MEIPASS`）。

## 10. Git/GitHub 约定

- 账号：使用发布者自己的 GitHub 账号
- 仓库名：`avata360-studio`
- 分支：`main`（本地可用 `master`，push 后确认远端默认分支）
- 提交信息用英文或中文均可，但不要包含真实照片路径、GPS、序列号。
- `gh auth status` 应显示已登录；不要打印 token。

## 11. 常见坑

- **DNG 读取出 0/黑图**：检查是否只读了 960 preview；raw 在 SubIFD0 tile，需 rawpy 或按行对还原。
- **Lightroom 里偏紫/偏品红**：说明导出前用了带白平衡的 `read_srgb` 或 `use_camera_wb=True`。
- **接缝重影**：先跑自动标定，接缝羽化 2–3°；对比度高的近景可 1°。
- **DNG 打不开**：用 `DNGFile`/`dngwriter` 的标签检查，确认 IFD0 是 LinearRaw，不是 CFA。
- **中文路径**：所有 `cv2.imwrite/imread` 必须走 `avata360.utils` 的 unicode 封装。

