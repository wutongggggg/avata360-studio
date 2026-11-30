# 第二步：GitHub 调研摘要（Avata 360 标定 / 拼接）

> 完整报告见 [`research/avata360_research.md`](../research/avata360_research.md)。

## 1. 最重要的项目：harry7557558/spirula-studio PR #128

- PR：<https://github.com/harry7557558/spirula-studio/pull/128>
  “sfm: DJI Avata 360 telemetry, attitude and factory lens calibration”
- 该 PR 读取 Avata 360 `.OSV/.LRF` 视频头里的 `djmd` 元数据 `StreamMeta.5`
  （`PanoDewarpParams`），给每个镜头提供工厂标定：
  - 模型：**Kannala-Brandt 5 个径向项 + 切向 p1/p2**，像素坐标定义在 3840×3840 帧；
  - 字段：`fx,fy,cx,cy`（字段 1–4）、`k1..k5`（5–8、15）、`p1,p2`（20）、
    `lens_model`（24）、外参四元数（26）；
  - `2.5.4` = master（track 0），`2.5.3` = slave（track 1）；
  - 真实样例（3840 域）：master `fx≈1038.19, cx≈1926.75, cy≈1923.78,
    k1=0.09096, k2=-0.04676, k3=0.03016, k4=-0.01177, k5=0.00143`；
    slave `fx≈1046.98, cx≈1906.92, cy≈1911.23, k1=0.06743, ...`。
  - 若 DNG 7680×7680 与视频 3840×3840 是 2×2 binning 关系，f/cx/cy 乘 2、k/p 不变。
- 该 PR 只处理视频，不读 DNG；但这些参数作为 DNG 自标定的强先验非常有用。

## 2. DSPROPT/avata360-studio — DjmdParser.cpp

- 仓库：<https://github.com/DSPROPT/avata360-studio>
- 源码：<https://github.com/DSPROPT/avata360-studio/blob/main/src/core/DjmdParser.cpp>
- 实现了与 PR #128 相同的字段映射：`parseLensMsg` 读取 `fx,fy,cx,cy,k1..k5,
  sensorW/H`，字段 26 解析四元数；外参 `R_cam = Rz(+90°) * Q_xyzw * Rz(-90°)`；
  无有效四元数时回退 `diag(-1,1,-1)`。
- 该仓库只处理 `.OSV/.LRF` 视频，不读 DNG。

## 3. zekepari/osv-to-pano — 接缝算法

- 仓库：<https://github.com/zekepari/osv-to-pano>
- `docs/native-pipeline.md`、`src/osv_pano/seam_strip.py`：
  - 球面窄条带（strip）沿镜头重叠区采样；
  - 双向 DIS 光流提供对齐证据；
  - 逐列动态规划选择一条周期闭合的 seam path（首尾环绕，邻列移动 ≤1 行）；
  - 成本含前向/反向流一致性、垂直流梯度、离带中心距离、无效区惩罚；
  - 最终线性羽化融合。
- 这套思路与我们“按角度羽化 + 可选自动标定”的方案一致；本软件用更轻量的
  角度权重融合，避免引入光流依赖。

## 4. 其他项目

| 项目 | 结论 |
|---|---|
| `wagatan/Avata360tool` | 空仓库（无 commit/release），不可用 |
| `PanoCool` | 闭源免费网页 DNG/JPG 双鱼眼拼接器，支持 UP/DOWN 上传、手动地平线、导出 equirect，无公开算法 |
| `itaim18/avata360-viewer` | 三维/高斯泼溅 viewer，不做 DNG 拼接 |
| `DSPROPT/avata360-studio` | 视频 OSV 查看/重构帧工具，不读 DNG |

## 5. 对 DNG 自标定的启发

1. 两个 DNG 是 per-lens RAW，没有工厂标定；工厂 `PanoDewarpParams` 只存在于视频。
2. 单对 DNG 只有 80°–100° 重叠环，直接放开所有畸变参数会过拟合。
3. 本软件采用：
   - 内置 Avata360 通用镜头形状（equisolid + 多项式修正，`r(θ)=2f·sin(θ/2)+aθ³+bθ⁵`）；
   - 自动标定只优化每镜头 `f, cx, cy` 和相对旋转 `R`（固定 a,b 形状）；
   - 80°–100° 环 SIFT 匹配 + Kabsch 初值 + soft-L1 联合优化；
   - 本机样本：1368 个匹配点，残差 p50≈0.38 px / p90≈1.07 px（1920 工作分辨率）。
4. 若用户同时有同机 `.OSV/.LRF`，可优先读取 `PanoDewarpParams` 的
   `2.5.4/2.5.3` 作为工厂初值，再用 DNG 微调（本软件暂未实现 OSV 读取，
   但标定 JSON 可直接手工替换）。
