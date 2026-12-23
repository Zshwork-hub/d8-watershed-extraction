---
name: d8-watershed-extraction
description: 从已有的 D8 流向/汇流累积栅格按站点坐标提取上游流域，处理出口捕捉、河道阈值和汇流口歧义，做参考流域验证，并按用户选择导出 GPKG、逐站/合并 SHP、出口点、坐标表等。适用于 DEM 流域提取、集水区、QGIS MCP 或 QGIS/GDAL Python 工作流；附带可移植、无硬编码路径的脚本模板。
---

# D8 上游流域提取与验证

用站点坐标从已有的 D8 水文栅格中提取上游流域，并做可复核的质量检查。优先用这里验证过的脚本模板，不要让模型每次从零写栅格算法，也不要猜路径。

## 边界

- **适用**：已有 `FlowDir`（D8，ArcGIS 1/2/4/8/16/32/64/128 编码）、`FlowAcc`，可选 `StreamLink`。栅格可以是一整块全国/省级大 GeoTIFF，也可以有多个分幅。
- **不适用**：只有原始 DEM、尚未填洼/算流向。先让用户用 QGIS/GRASS/ArcGIS 等生成并经检查的 D8 产物；不要自行假设原 DEM 可以直接流向提取。
- **依赖**：QGIS 自带的 Python（GDAL、numpy）最省事；`shapely` 可选（只增加 Hausdorff 指标）。脚本不含任何路径或阈值常量；全部由参数传入。

## 不可违反的规则

1. **不要硬编码任何路径、用户名、投影 EPSG、站点号或阈值。** 每次从用户输入、`--help` 或实际文件元数据获取；路径用引号包好。拿到本 skill 不代表可以复用另一台电脑的目录。
2. **不要把全国栅格整幅加载到 QGIS 画布或整幅读入内存。** 只读出口周围窗口；需要掩膜时输出小窗口 GeoTIFF。QGIS MCP 只用于看结果/渲染（可选）。
3. **先核对网格**：`FlowDir` 是网格和 CRS 的权威；`FlowAcc`（以及 `StreamLink`）必须与其行列数、GeoTransform 相同。读 `.tif.xml` 的 ArcGIS lineage 可确认填洼、D8、FlowAcc 单位和阈值。
4. **不要用“欧氏距离最近河道像元”自动吸附。** 站点已在河道/出口上 → `direct`；站点不在河道上 → 沿 `FlowDir` 下泄到第一条有效 `StreamLink` 河道 → `flow`。两者都不是时不要猜，停下来问或提供更合适的河道阈值数据。
5. **每条结果必须过这些硬检**，失败不要当成功交付：
   - BFS 像元数 == `FlowAcc + 1`（本数据集 ArcGIS D8 的 FlowAcc 不含自身；若你的数据含自身，先以小流域校准这条等式）；
   - 最终窗口四边没有任何流域像元，说明窗口包住了整个流域；
   - 原始站点在多边形内（flow 吸附必须满足；不满足说明吸附错或坐标错）；
   - 多边形有效（valid），面积 == 像元数 × 像元面积；
   - 参考对比只在同一投影（以 FlowDir CRS 为准）下做面积差、IoU。
6. **汇流口/分水岭附近必须人工复核。** `--snap flow` 的结果要看 `snap_candidates.csv` 和 `review_flag`，不要盲信；必要时做多点扰动或和已知控制面积对比。
7. **如果存在 `Watersh.tif/shp`**，先读它的处理 lineage 和数值范围。用 `StreamLink` 作 pour point 的 ArcGIS Watershed 往往给出的是**河段级局部子流域（增量）**，不是站点以上全流域。不要直接拿该多边形的面积当“站点以上面积”；以 FlowAcc/独立 BFS 校验。
8. **不要把用户的真实数据提交到技能仓库或当作示例。** 站点 ID/名称/坐标、参考流域、站点属性、面积/边界/掩膜结果、截图、绝对路径和用户名都可能敏感；未经明确许可不得写进 `SKILL.md`、README、示例、issue/PR 或 Git 历史。公开示例只能使用明显虚构的占位值；验证经验必须匿名化，删除站名、编号、精确坐标、精确面积、像元行列号、参考流域名等可识别细节。修改或发布本 skill 前先做一次泄漏检查。

## 先做什么：清点输入（只读）

- 用 `gdalinfo -json -nomd <FlowDir.tif>` 查 CRS、大小、GeoTransform、nodata；对 FlowAcc/StreamLink 同样核对。
- 查 `*.tif.xml` 的 lineage：`Fill → FlowDirection(D8) → FlowAccumulation`，以及 `FlowAcc >= threshold` 的河流阈值（常见 10000 像元 = 81 km²）。**阈值因项目而异，不要当常量。**
- 站点：
  - 如果给的是表格：确认经度列、纬度列、坐标系和有效的站点 ID；**不要用可能属于其他网格的 row/col 列**，自己从 lon/lat 重算像元。
  - 如果给的是点 shapefile/GPKG：确认其 CRS、点坐标与属性，不依赖图层内的 row/col。
  - 若点表是旧 `.xls`，用现有环境可读的方式导出 CSV（pandas+xlrd/calamine 或 QGIS Python）；不要猜表头。
- 用实际值判断每个站点：
  - 站点像元 FlowAcc / 是否 StreamLink 像元；
  - 是否经过人工修正（已到河道/出口）→ `direct`；
  - 若未到河道 → `flow`；
  - 小集水区：若 `FlowAcc + 1` 的像元数小于 `StreamLink` 阈值，则它进不了 StreamLink。若站点是坝/水库溢洪口/已确认出口，用 `direct`；否则要找更低阈值的河网（如 FlowAcc>=1000/100）或停止追问，**绝不能顺流追到下游更大的主河道**。

清点完成后，给用户一句简短结论：数据是否同网格、FlowDir 的 CRS、FlowAcc 单位/阈值、哪些站点在河道上、哪些需要 flow 吸附、哪些缺数据。

## 流程与命令

以下 `python` 指带 GDAL/numpy 的 Python；Windows 的 QGIS 通常有 `bin/python-qgis-ltr.bat`，也可用 conda 里带 `osgeo` 的环境。`<SKILL_DIR>` 是本文件所在目录。

### 1. 批量提取

准备 `stations.csv`（UTF-8，列名可用 `--lon-col/--lat-col/--id-col` 指定）：

```csv
station_id,lon,lat
SAMPLE_A,0.1000,0.1000
SAMPLE_B,0.2000,0.2000
```

上面是明显虚构的格式示例，不是实际站点坐标；不得把用户的真实站点表写进模板或仓库。

```text
python <SKILL_DIR>/scripts/extract_watersheds.py \
  --flowdir <FLOWDIR.tif> --flowacc <FLOWACC.tif> --streamlink <STREAMLINK.tif> \
  --stations <stations.csv> --id-col station_id --lon-col lon --lat-col lat \
  --src-crs EPSG:4326 --snap direct --out-dir <OUT_DIR>
```

需要沿流向吸附时把 `--snap direct` 换成 `--snap flow`（此时 `--streamlink` 必填）。不要对已确认在出口像元上的站点做 flow（虽然通常 steps=0，但显式 `direct` 更清楚）。

输出在 `<OUT_DIR>`：`upstream_watersheds.gpkg`（`upstream_watersheds`/`outlet_points`/`station_points_input`）、`upstream_watersheds_summary.csv`、`upstream_watersheds_run.json`、`snap_candidates.csv`、`extraction_errors.csv`、`masks/*.tif`。

### 2. 审阅吸附结果

- `upstream_watersheds_summary.csv` 每行：站点坐标→出口行列、`snap_mode`、`snap_path_steps`、`snap_path_length_m`、`snap_distance_m`、`FlowAcc`、`basin_cells`、`area_km2`、`streamlink_id`、`review_flag` 等。
- **`review_flag=1` 必须人工看**：它表示欧氏最近的有效 StreamLink 像元不是本次实际使用的出口（flow 吸附在大流域常会触发，尤其在汇流口附近）。在 `snap_candidates.csv` 查看每个候选的 StreamLink ID、距离、FlowAcc、按 `(FlowAcc+1)×像元面积` 推算的面积、是否选中。若最近候选属另一条支流，或候选面积与已知控制面积不符，不要直接采用结果。
- 若候选有多个不同 StreamLink ID 且距离接近，或有异常大的 `snap_path_steps`、`snap_distance_m`，标为歧义待确认。可进一步：对站点坐标在合理误差范围内做微扰重算，结果跳变即高风险；比已知集水面积/水文站控制面积；叠加影像和河网手核。
- 给用户报告时列出：用了哪种 snap 模式、直接/吸附后的出口位置、距离、`FlowAcc`/像元数、面积和所有失败/被标记的站点。

### 3. 与参考流域验证（可选，但推荐）

准备 `cases.csv`：必须 `case_id,reference_path,snap_mode`，坐标用 `lon,lat`（配 `--src-crs`）或 `point_path`；可选 `reference_layer`/`point_layer`（多图层 GPKG）、`src_crs`。参考多边形自动重投影到 FlowDir CRS；无效参考（如 ArcGIS ring self-intersection）会 `MakeValid` 后再比，并记录原有效性。

```text
python <SKILL_DIR>/scripts/validate_against_reference.py \
  --flowdir <FLOWDIR.tif> --flowacc <FLOWACC.tif> --streamlink <STREAMLINK.tif> \
  --manifest <cases.csv> --out-dir <VALIDATION_OUT_DIR>
```

输出 `validation.gpkg`（本次流域/参考流域/出口点）、`validation_metrics.csv`、`validation_summary.json`、`snap_candidates.csv`、`masks/`。指标包含面积差、相对差、交集/并集、IoU、参考被覆盖比例、本次在参考内的比例、Hausdorff 边界偏差（若 shapely 可用）。

**对不上时先诊断出口，不要先怪算法**：

- 参考流域内 `FlowAcc` 最大的像元就是它实际对应出口最可能的位置（结合 StreamLink）。用它的位置和 `FlowAcc` 与站点位置/流量比较；
- 如果参考面积约等于 `FlowAcc(参考出口)+1` 的像元面积，而和站点出口不一致，就是站点与参考错配；
- 只有参考面积≈站点出口的上游面积、且几何仍差很多时，才考虑流向数据版本、阈值或边界数据差异；必须给出证据和不能验证的边界。
- 跨投影比较会产生假的面积差。例如同一小流域在 UTM48N 与 UTM49N 下可差约 0.9%；要么统一到 FlowDir CRS，要么明确注明用的是哪个面积（椭球面积或等面积投影）。
- 多流域可能嵌套（如上游水库集水区完全在下游水库内）。检查两两交集，报告并集面积，不要把它们当独立样本。

### 4. 可选：在 QGIS 中查看

`scripts/extract_watersheds.py` 的 GPKG 可直接被 QGIS 读取。若 QGIS MCP 连接正常，可在 DSH 对话里让模型按需加载 QGIS 工具、添加 GPKG 图层、按站点着色、渲染预览；不需要把全国源栅格加载进 QGIS。MCP 不可用时就只用 QGIS 的 Python/GDAL 跑脚本，不依赖 MCP 才能完成计算。

### 5. 导出前确认：先问清楚交付形式（若用户未指定）

**时机**：提取、出口复核与硬检完成后，正式整理/打包交付前，只问一次。不要一上来先问格式，也不要逐个文件追问。

- 用户已经明确说了要哪些文件（例如“逐站 SHP、出口点 SHP 和 XLSX 坐标表”）：直接照做，不再重复问。
- 用户只说“要 SHP”：先确认是**每站一个 SHP**，还是**一个包含全部流域的合并 SHP**，还是两种都要。“SHP”不是一种粒度。
- 用户说“按默认/你看着办”：给 **GPKG + 坐标对照表（XLSX+CSV） + 出口站点 SHP**；不批量生成逐站 SHP、逐站掩膜、PNG、QGIS 工程。默认包之外的都按需。

未指定时，用一次 `ask_user_question` 问两个问题（选项措辞和格式约定见 `references/export-options.md`）：

1. **主空间成果（单选）**：汇总 GPKG（推荐基线）／GPKG + 逐站 SHP／GPKG + 合并 SHP／仅逐站 SHP／仅合并 SHP／全要（GPKG + 逐站 SHP + 合并 SHP）。
2. **附带交付（多选）**：出口站点 SHP／原站点 SHP／逐站掩膜 GeoTIFF／PNG 总览图／QGIS 工程 `.qgz`／都不要。

固定规则：

- **坐标对照表默认都出 XLSX + CSV**，不必问“Excel 还是 CSV”。至少包括：原站点 WGS84 经/纬度、最终采用的出口 WGS84 经/纬度、原点至出口距离、是否人工复核改取、出口像元行列（1 基）、流域面积、QC 状态和复核说明；方便时同时给 FlowDir CRS 的 X/Y。
- **质量底稿始终保留，不列入询问选项**：`upstream_watersheds_summary.csv`、`snap_candidates.csv`、`extraction_errors.csv`、`*_run.json` 以及出口复核记录、面积对照、QA 结果。即使交付文本里只链接选中的成果，这些底稿也留在输出目录供复算；若用户选“仅 SHP”，GPKG 可仅作内部底稿，不主动打包或作为交付链接。
- **正式交付说明写清**：坐标系以 FlowDir CRS 为准；面积 = 像元数 × 像元面积；`review_flag=1`/`review_required=1` 的站点和失败项必须向用户交代；“修正后坐标”指最终实际采用的出口像元中心，并用单独字段说明是否人工复核改取。
- **不要把长复核说明塞进 SHP 字段**：Shapefile 的 DBF 字段名最多 10 个字符。使用明确的短字段名，并在 README/字段表里给出对照；完整复核说明保留在坐标表/README/CSV 中。

## 交付前检查清单

- [ ] 报告的路径/坐标/投影确实来自当前用户机器，不是模板示例路径
- [ ] FlowDir/FlowAcc/StreamLink 网格一致；FlowAcc 单位已验证
- [ ] 每个站点都有明确 snap 模式与出口（无默认静默 nearest）
- [ ] 所有结果：BFS 像元数=FlowAcc+1、窗口不碰边界、几何有效、面积一致、站点在流域内
- [ ] `review_flag=1`、错误 `extraction_errors.csv`/`validation_errors.csv` 已向用户交代
- [ ] 与参考比较在同一投影；无效参考已 MakeValid；跨投影的面积注记清楚
- [ ] 图层/SRS/面积单位/阈值/限制已写入结果说明
- [ ] 若用户未指定导出类型，已确认“主空间成果（单选）+ 附带交付（多选）”；SHP 已明确是逐站还是合并
- [ ] 坐标对照表给出原站点坐标和最终采用出口坐标，并说明是否人工复核改取
- [ ] 若修改/发布 skill 或上传仓库：已确认不含真实站点表、坐标、验证案例细节、用户名或本机路径

## 资源

- `references/method-and-guardrails.md`：算法、公式、D8 编码、窗口策略、阈值/陷阱、指标定义
- `references/export-options.md`：导出前两问的选项模板、默认包、文件格式与命名约定
- `references/anonymous-lessons.md`：匿名化的方法教训（不含站名、站点编号、坐标、面积等可识别数据）
- `examples/stations.example.csv`、`examples/validation_manifest.example.csv`：输入格式示例（占位符，不能直接当真实数据）
- `scripts/d8_watershed_lib.py`：核心库（可被再次 import）
- `scripts/extract_watersheds.py`、`scripts/validate_against_reference.py`：命令行模板
- `README.md`：安装、GitHub 更新、最短用法与导出选项摘要
