# D8 Watershed Extraction

从已有的 **D8 流向（FlowDir）+ 汇流累积（FlowAcc）** 栅格，根据站点经纬度批量提取上游控制流域，并完成像元级质量检查、出口歧义复核和参考流域验证。

本项目既可以作为 Agent Skill 使用，也可以直接调用其中的 QGIS/GDAL Python 脚本。适用于已经完成填洼和流向计算的 D8 水文栅格；不负责从原始 DEM 生成流向。

## 主要特性

- **流向一致的出口捕捉**：站点在河道上时用 `direct`；不在河道上时沿 FlowDir 下泄到首个有效 StreamLink，不做欧氏最近吸附。
- **严格质量检查**：BFS 像元数 = `FlowAcc + 1`、搜索窗口不碰边、多边形有效、面积 = 像元数 × 像元面积、原站点落在流域内。
- **汇流口歧义审查**：输出附近 StreamLink 候选、距离、FlowAcc、推算面积和 `review_flag`，便于发现错支流或错误吸附。
- **小流域阈值处理**：识别低于 StreamLink 阈值的集水区，避免误追到下游大河。
- **参考流域验证**：自动重投影、无效几何修复，计算面积差、相对差、IoU、覆盖率和可选 Hausdorff 边界偏差。
- **多种交付形式**：通过 Agent 交互使用时，会在提取完成后询问所需格式，再导出 GPKG、逐站或合并 SHP、出口点 SHP、坐标表、掩膜、总览图等。
- **不写死路径和阈值**：所有路径、CRS、站点列名和河网阈值由参数或实际栅格元数据确定。

## 环境要求

- Python 3.10+
- GDAL/OGR（`osgeo`）和 NumPy
- [可选] Shapely：仅用于增加 Hausdorff 距离指标
- 推荐使用 QGIS 自带 Python，例如 Windows 下的 `bin/python-qgis-ltr.bat`

已在 QGIS 3.44.14、GDAL 3.13.3 上测试。

## 安装

克隆仓库到本地 skills 目录：

```bash
git clone https://github.com/Zshwork-hub/d8-watershed-extraction.git
```

DSH 用户可将整个目录放入用户级 skills 根目录（如 `~/.agents/skills/` 或 `~/.dsh/skills/`），或放入项目的 `.dsh/skills/` / `.agents/skills/`。其它遵循 `SKILL.md` 约定的 Agent 工具按各自的 skills 目录安装即可。

不使用 Agent 时，直接运行 `scripts/` 中的命令行脚本即可。

## 快速开始

### 1. 准备站点表

`stations.csv` 至少包含站点 ID 与经纬度。下面是格式示例（坐标为虚构值）：

```csv
station_id,lon,lat
SAMPLE_A,0.1000,0.1000
SAMPLE_B,0.2000,0.2000
```

### 2. 批量提取

```bash
python scripts/extract_watersheds.py \
  --flowdir FlowDir.tif \
  --flowacc FlowAcc.tif \
  --streamlink StreamLink.tif \
  --stations stations.csv \
  --id-col station_id --lon-col lon --lat-col lat \
  --src-crs EPSG:4326 \
  --snap flow \
  --out-dir out
```

`--snap` 的两种模式：

| 模式 | 适用情况 |
|---|---|
| `direct` | 站点坐标已经位于出口/河道像元（如人工修正点、坝址） |
| `flow` | 站点不在河道上，需要沿 FlowDir 找到首个有效 StreamLink 像元；需要 `--streamlink` |

输出目录包含：

- `upstream_watersheds.gpkg`：流域、采用出口点、原站点三个图层
- `upstream_watersheds_summary.csv`：面积、像元数、FlowAcc、出口、吸附路径、复核标记
- `snap_candidates.csv`：站点附近的 StreamLink 候选（诊断用）
- `extraction_errors.csv`：失败记录
- `masks/`：每个流域的小窗口 GeoTIFF 掩膜

### 3. 检查结果

先查看 `upstream_watersheds_summary.csv` 和 `snap_candidates.csv`。`review_flag=1` 表示欧氏最近 StreamLink 像元不是最终采用的出口，需要复核；`extraction_errors.csv` 非空时说明有站点未通过检查。

### 4. 与参考流域验证（可选）

准备 `cases.csv`，每行包含 `case_id`、`reference_path`、`snap_mode`，以及 `lon,lat` 或 `point_path`：

```csv
case_id,reference_path,snap_mode,lon,lat
case_a,/path/to/reference_a.gpkg,direct,0.1000,0.1000
case_b,/path/to/reference_b.gpkg,flow,0.2000,0.2000
```

```bash
python scripts/validate_against_reference.py \
  --flowdir FlowDir.tif --flowacc FlowAcc.tif --streamlink StreamLink.tif \
  --manifest cases.csv --out-dir validation_out
```

输出 `validation.gpkg`、`validation_metrics.csv` 和 `validation_summary.json`，包含面积差、相对差、交集/并集、IoU、覆盖率及边界偏差等指标。

## 导出形式

在 Agent 对话中使用时，技能会在提取和复核完成后按需选择以下成果：

- **汇总 GPKG**（推荐基线）
- **逐站 SHP**：每个站点一个独立 Shapefile
- **合并 SHP**：全部流域在同一个 Shapefile
- **出口站点 SHP**：最终采用出口的点图层
- **原站点 SHP**
- **坐标对照表**（XLSX + CSV）：原站点坐标、修正后的采用出口坐标、位移、是否人工复核改取、出口像元行列号、面积和复核说明
- **逐站掩膜 GeoTIFF、PNG 总览图、QGIS 工程**

未指定时默认提供 **GPKG + 坐标对照表 + 出口站点 SHP**。完整选项、字段和文件名约定见 [`references/export-options.md`](references/export-options.md)。

## 仓库结构

```text
.
├── SKILL.md                          Agent 使用的完整工作流与决策规则
├── scripts/
│   ├── d8_watershed_lib.py          核心库（窗口、BFS、多边形化、比较指标）
│   ├── extract_watersheds.py        批量提取 CLI
│   └── validate_against_reference.py 参考流域验证 CLI
├── references/
│   ├── method-and-guardrails.md     算法、阈值与核查细则
│   ├── export-options.md            导出选项与格式约定
│   └── anonymous-lessons.md         匿名化的方法经验
├── examples/                        格式示例（虚构占位值）
└── CHANGELOG.md
```

## 注意事项

- 输入应为同一网格的 FlowDir、FlowAcc 和（可选）StreamLink。FlowDir 是网格和 CRS 的权威。
- 本工具计算的是基于栅格的地形汇流区，不是法定流域界线；在平原、水库回水区、人工渠道等位置，D8 结果需结合专业判断。
- `validated=1` 表示通过本技能的数值、几何和站点落区检查，不代表与外部参考一致；参考对比仍需检查是否对应同一出口和同一投影。
- 低于 StreamLink 阈值的小流域可能没有河道像元。此时应确认实际出口后使用 `direct`，或使用更低阈值河网，不能自动追到下游干流。
- `references/anonymous-lessons.md` 只包含方法层面的经验；仓库不包含实际项目的站点、坐标、参考流域或提取成果。

## 参与贡献

欢迎提交 issue 和 pull request。报告问题时请附最小复现步骤、软件版本和错误信息；测试数据请使用虚构占位值或可公开分享的示例数据。

## 文档

- [`SKILL.md`](SKILL.md)：完整使用流程与规则
- [`references/method-and-guardrails.md`](references/method-and-guardrails.md)：算法和检查细则
- [`references/export-options.md`](references/export-options.md)：导出类型和文件约定
- [`CHANGELOG.md`](CHANGELOG.md)：更新记录
