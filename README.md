# d8-watershed-extraction

可分享的 DSH/Agent Skill：从已有的 **D8 流向 + 汇流累积** 栅格，用站点 lon/lat 批量提取上游流域，处理河道吸附、小流域阈值和汇流口歧义，并与参考流域做严格对比验证。计算和验证通过后，技能会**先询问使用者要哪种交付形式**，再按选择导出 GPKG、逐站/合并 SHP、出口点 SHP、坐标表等。

**仓库地址**：https://github.com/Zshwork-hub/d8-watershed-extraction

本仓库是此后维护和更新的唯一主来源。请勿把真实站点表、坐标、提取结果或参考流域作为示例上传。

**没有写死任何路径、用户名、EPSG、阈值或站点数据。** 所有输入都是命令行参数；脚本从 FlowDir 读取实际 CRS 和 GeoTransform。换一台电脑使用时，需要各自的 DEM/水文栅格路径和站点表。

## 安装与更新

### DSH / 遵循 SKILL.md 的 agent 工具

把本仓库克隆到任一被扫描的 skills 根目录，例如 `<skills根目录>/d8-watershed-extraction`：

```text
git clone https://github.com/Zshwork-hub/d8-watershed-extraction.git <skills根目录>/d8-watershed-extraction
```

常见用户级根目录（任选其一用实际绝对路径替换）：

- `~/.agents/skills/`
- `~/.dsh/skills/`

项目级也可放在 `<项目>/.dsh/skills/d8-watershed-extraction/` 或 `<项目>/.agents/skills/d8-watershed-extraction/`。目录中应有 `SKILL.md`、`scripts/`、`references/`、`examples/`、`README.md`。DSH 的本地 skill provider 会扫描并热更新；下一次新会话/工具目录刷新后可在 skill 列表看到 `d8-watershed-extraction`。

以后更新只需：

```text
git -C <skills根目录>/d8-watershed-extraction pull --ff-only
```

也可下载仓库 zip 后解压到同一位置。若手工复制安装，别忘了同步删除旧版本里已移除的文件（如旧版验证案例页）。

## 环境

- QGIS 自带 Python（推荐）：有 `osgeo` (GDAL/OGR)、numpy；Windows 例如 `<QGIS安装目录>/bin/python-qgis-ltr.bat`。
- 或者任何带 GDAL Python bindings 和 numpy 的 Python 环境。`shapely` 可选，仅用于增加 Hausdorff 边界偏差。
- 开发/测试环境：QGIS 3.44.14、GDAL 3.13.3。

可在 skill 目录先检查：

```text
python scripts/extract_watersheds.py --help
python scripts/validate_against_reference.py --help
```

## 最短用法

1. 读 `SKILL.md`（给 agent 的完整决策规则）。
2. 准备 `stations.csv`（下面只是明显虚构的格式示例，不是实际站点）：

```csv
station_id,lon,lat
SAMPLE_A,0.1000,0.1000
SAMPLE_B,0.2000,0.2000
```

3. 提取（路径是占位符，换成自己机器上的）：

```text
python scripts/extract_watersheds.py \
  --flowdir <FlowDir.tif> --flowacc <FlowAcc.tif> --streamlink <StreamLink.tif> \
  --stations <stations.csv> --id-col station_id --lon-col lon --lat-col lat \
  --src-crs EPSG:4326 --snap direct --out-dir <OUT_DIR>
```

`--snap direct` 用于**已经人工修正到河道/出口像元**的站点（也用于水库坝址、已确认出口的小流域）；`--snap flow` 用于未在河道上的点，会沿 FlowDir 下泄到首个 StreamLink 像元。**永远不要用欧氏最近河道自动吸附。** 低于 StreamLink 阈值的小流域要用 `direct` 或更低阈值河网，不能顺流追到下游大河道。

4. 看 `<OUT_DIR>/upstream_watersheds_summary.csv` 和 `snap_candidates.csv`；`review_flag=1` 的站点必须复核。`extraction_errors.csv` 非空时不要当成功。
5. 需要验证参考流域时：准备 `cases.csv`（`case_id,reference_path,snap_mode` 加 `lon,lat` 或 `point_path`），运行 `scripts/validate_against_reference.py --manifest cases.csv --out-dir <OUT>`。输出面积差、IoU、交集/覆盖率和 GPKG 图层。
6. 结果通过硬检与复核后，**若用户还没说交付哪种文件，按 `SKILL.md` 的“导出前确认”询问**；用户已经明确格式时直接照做。

示例文件在 `examples/`，全部是格式占位符或明显虚构值，不能直接当真实数据。

## 导出前问什么

完整选项模板、默认包和文件约定见 `references/export-options.md`。简称：

1. **主空间成果（单选）**：汇总 GPKG／GPKG + 逐站 SHP／GPKG + 合并 SHP／仅逐站 SHP／仅合并 SHP／全要。
2. **附带交付（多选）**：出口站点 SHP／原站点 SHP／逐站掩膜 GeoTIFF／PNG 总览图／QGIS 工程 `.qgz`／都不要。

固定附带 **坐标对照表（XLSX + CSV）**：原站点坐标、最终采用的出口坐标、位移、是否人工复核改取、出口行列号、面积、QC 状态和复核说明。默认包为 **汇总 GPKG + 坐标表 + 出口站点 SHP**。“要 SHP”必须先明确是逐站拆分还是合并成一个。

## 包含内容

- `SKILL.md` — 主要工作流、硬性检查、出口捕捉与复核、导出前确认、隐私规则
- `references/method-and-guardrails.md` — D8 编码、反向 BFS、自适应窗口、阈值与歧义审查、独立控制面积复核、指标公式、失败排查
- `references/export-options.md` — 导出前两问的选项模板、默认包、SHP/坐标表/掩膜/QGIS 交付约定
- `references/anonymous-lessons.md` — 匿名化的方法教训（不含站名、站号、坐标、面积等可识别数据）
- `scripts/d8_watershed_lib.py` — 可被再次 import 的核心库
- `scripts/extract_watersheds.py` — 批量提取 CLI
- `scripts/validate_against_reference.py` — 参考流域验证 CLI
- `examples/` — 纯格式占位示例

## 隐私与公开仓库

- **只提交方法、模板、说明和虚构示例。** 不提交真实 `stations.csv`、站点 ID/名称/坐标、参考流域、任何提取多边形/面积/掩膜/截图/日志，也不要提交带用户名或绝对路径的输出。
- 验证经验以 `references/anonymous-lessons.md` 的匿名形式记录：不写站名/站号、精确坐标、面积、像元行列号、StreamLink 编号或参考流域名。
- 生成示例时只用 `SAMPLE_A`、`0.1000` 这类明显占位值，并注明虚构。
- 提交前自查：仓库内不能出现真实业务路径、用户名、站点信息或任务输出；如果拿不准，默认不公开，先问用户。

## 提醒

- 本工具只做基于已有 D8 栅格的地形汇流计算，不替代对站点断面、DEM 来源、人工渠道、水库回水、平坦区流向的领域判断。
- 结果中的 `validated=1` 表示通过本 skill 的像元数/窗口/几何/站点落区硬检；与独立参考/控制面积是否一致仍要看指标并解释（例如参考错配或投影差异）。
