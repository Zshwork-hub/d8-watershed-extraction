# D8 流域提取方法与检查细则

这是 `SKILL.md` 的展开参考。所有数字例子都只是为了说明，不应写进脚本作为阈值或路径。

## 1. 数据模型

- `FlowDir`：D8 流向。ArcGIS 常用编码为 `1=E, 2=SE, 4=S, 8=SW, 16=W, 32=NW, 64=N, 128=NE`。行列方向：行向下为南。
- `FlowAcc`：D8 汇流累积。**单位要验证**：本 skill 在实测 ArcGIS 产物里观察到 FlowAcc 是上游像元数（不含自身），所以 `basin_cells = FlowAcc + 1`。若别的软件/设置包含自身，公式可能是 `basin_cells = FlowAcc`；用小流域已知面积或输出分布核实，不要把 +1 当定律。
- `StreamLink`：可选；通常由 `Con(FlowAcc >= threshold, stream_raster)` → StreamLink 算法得到。阈值常见 10000 像元，按 90 m 像元约 81 km²，但**阈值以用户数据为准**。
- CRS：使用 FlowDir 的 CRS 作为唯一权威。若它是投影坐标（如 UTM），`GetArea()`/形状面积单位为 m²，可除 1e6 得 km²。若 FlowDir 是地理坐标，应先转到等面积/适合的投影再比面积，不能直接拿度数面积。
- 网格：FlowDir/FlowAcc/StreamLink 应具有相同 RasterXSize、RasterYSize、GeoTransform。若不是，报错而不是重采样猜测。

## 2. 反向 BFS（核心）

`FlowDir[r,c]` 给出当前像元流向的**一个**邻居（下游）。从出口像元 `O` 出发：

```
visited = {O}; frontier = [O]
while frontier:
    new = []
    for C in frontier:
        for direction d in 8-neighbours:
            N = C - move[d]       # 候选上游邻居
            if FlowDir[N] == d and N not in visited:
                visited.add(N); new.append(N)
    frontier = new
```

要点：

- 这是沿流向图**逆向**搜索；不需要先把栅格调转。判据是“邻居的箭头指向当前像元”，不是高程更高，也不是相邻就收。
- 可以按层 Frontier 用 numpy 向量化：对 8 个 code 分别算 `flow[ny,nx]==code & ~visited`，加入新 frontier。避免纯 Python 遍历百万像元。
- BFS 只决定遍历顺序；用 DFS 得到同一集合。分层广度优先便于控制 frontier 和计算 BFS 层数（约等于最长流路像元数）。
- 结果含出口自身。面积 = 像元数 × `abs(gt[1]*gt[5])`（投影平面）；若 gt 有旋转项，用 det 或转换。
- 校验：`count(visited) == FlowAcc[O] + 1`。不一致通常是：FlowDir/FlowAcc 不来自同一流程、窗口没包全、出口不对、或 FlowAcc 单位/含自身不同。

## 3. 自适应窗口

不能把全国/全省栅格整幅加载进内存。模板 `adaptive_upstream_window`：

1. 初值 `half = max(32, ceil(0.75*sqrt(FlowAcc+1)))`（FlowAcc 未知时默认 256 像元）。
2. 读 `[r-half..r+half] × [c-half..c+half]` 的 FlowDir 窗口，做 BFS。
3. 若 BFS 结果的**任何像元碰到窗口边框**（任一边），说明流域可能被截断：只向碰到的那一侧扩大（扩大约该方向当前跨度的一半），重做 BFS。
4. 直到四边都不碰；再核对像元数=FlowAcc+1。
5. 若碰的是整幅数据集的边界（r=0/H-1 等），不能确认闭合 → 标 incomplete，要求换更完整的输入，不能硬说完整。
6. 设 `--max-window-cells` 上限（默认约 3 亿像元=300MB uint8），防止内存耗尽。超大流域时：先确认可用内存；或用行政区/流域分块、提高上限、或在 QGIS/GRASS 做窗口化处理。不要悄悄用被截断窗口。

输出掩膜要裁剪到 visited 外接框+1 像元（模板 `polygonize_mask` 做），这样文件小、只保留必要块。

## 4. 出口捕捉

### 4.1 站点已在出口/河道像元：`direct`

若用户已手工把站点移到河道/水库坝址，或其坐标本身是出口：

- 出口 = 站点所在像元 `(row, col)`，直接 BFS。
- 验证 station point 在多边形内、`FlowAcc+1` 像元。
- 不要求 StreamLink 存在：小流域可能低于阈值，没有 StreamLink 编号。
- 这是对“手工修正过到河道上”的点最忠实的方式，不能用其它点替代。

### 4.2 站点不在河道：`flow`（流向一致性吸附）

不要取欧氏最近河道像元。正确做法是从站点像元沿 `FlowDir` 逐像元向下游走：

1. 当前像元若是有效 `StreamLink` 像元 → 它就是出口；
2. 否则取 `FlowDir` 的箭头到下一个像元，继续；
3. 记录步数、路径长度（沿 D8 方向累计）、出口 + StreamLink ID；
4. 以此出口做 BFS 并验证。

为什么不能 nearest：在汇流口/分汊附近两个支流像元可能只差几十米；有误差的站点坐标会吸到另一支流。即使 nearest 和真实出口是同一个 StreamLink ID，nearest 也可能在真实汇入口的上游，用它得到的流域不包含原站点。**原始站点必须落在结果多边形内**可抓出这类错误。

### 4.3 StreamLink 阈值陷阱

`FlowAcc >= threshold`（如 10000 像元）只表示“河道图层”。低于阈值的小流域，其出口甚至整个集水区可能没有 StreamLink 像元（FlowDir/FlowAcc 数据仍在）：

- 若用户已把点修正到出口/坝址 → `direct`；
- 否则不能顺流一路追到下游的主河道（那不属于站点以上流域，会算大）。需要更低阈值的河网（比如 FlowAcc>=1000/100，视项目）或人工确认出口，或停止并问用户。
- 用小流域面积或 FlowAcc 判断：`FlowAcc+1` 小于阈值→ 必然没有达标像元。

### 4.4 汇流口歧义审查（必须）

模板在 `snap_candidates.csv` 列出站点附近每个不同 StreamLink ID 的最近像元：ID、距离、行列、FlowAcc、按 `(FlowAcc+1)×像元面积` 推算的面积、是否选中出口。summary 中的 `review_flag=1` 表示**欧氏最近流道像元 ≠ 实际使用出口**，必须看：

- 最近候选是否另一支流/另一 ID？选中出口的候选是否有合理 FlowAcc？
- 同一 ID 但最近候选的 FlowAcc 明显不同（偏上/下游）→ 比较面积；原站点是否在本次多边形内。
- 用已知控制面积/水文站面积对照；用坐标不确定度范围做微扰：若结果跳变或切支流 → 高风险。
- 叠加影像、河名、坝址人工确认；不确定时向用户说明，不硬选一个。

### 4.5 用独立控制面积做出口复核

公开或用户提供的控制面积只能当作质量检查，不是 BFS 的输入；使用时必须同时记录来源和原值。

1. 若自动“第一条有效 StreamLink”出口的结果与可靠的控制面积相差很大，先检查站点像元沿 D8 的下游轨迹：记录每次进入新 StreamLink 段时的 FlowAcc、累计路径长和像元位置。上游支流汇入后 FlowAcc 可能阶跃上升，实际控制断面可能在汇合后的河段上。
2. 只把**原站点下游路径上的像元**列为候选；以距离目标控制面积最近（或首次达到）的像元重新做 BFS 和全部硬检。不要从地图上随便找一块面积接近的别处多边形。
3. 若目标面积小于自动出口且介于门槛前和进入大河道后的两个 FlowAcc 之间，可能是小河站的控制断面在汇流/大河道之前。检查原路径上进入大河前的最后一个控制像元或更低阈值河网；不能改用“最近河道像元”。
4. 如果最佳面积匹配的候选不在原站点下游路径上，则**原站点多半不在该候选流域内**（可能是旧站坐标、点位偏移或不同断面）。此时只能把它标为待核候选，不能把它伪装成原站点已通过硬检；交付时明确 `station_in_basin=0` 并请用户确认坐标。
5. 人工复核改取出口时同时记录自动首段出口、最终采用出口、各自 FlowAcc/面积、沿流向路径、原站点是否在最终流域内，以及复核理由。坐标对照表同时给原站点坐标和最终采用的出口坐标，并用字段区分“是否人工复核改取出口”。不要覆盖或丢弃自动结果。
6. 参考值不能验证的站点，只能报告“无独立对照”，不能写成“已验证一致”。

## 5. 参考对比指标

令 A=本次多边形，B=参考多边形（均在同一投影、同一 CRS 下）：

- `intersection = area(A ∩ B)`, `union = area(A ∪ B)`
- `IoU% = intersection/union ×100`
- `area_diff = area(A)-area(B)`，`rel% = diff/area(B)×100`
- `ref_covered% = intersection/area(B)×100`；`ours_inside_ref% = intersection/area(A)×100`
- `A-only = area(A\B)`、`B-only = area(B\A)`、`symdiff = A-only+B-only`
- `Hausdorff`：两条边界之间的最大最小距离（可选依赖 shapely）；它可能被一个小凸起支配，所以同时看面积与 IoU。

参考处理：

- 用参考层的 CRS 做重投影到 FlowDir CRS；`MakeValid` 修复 ArcGIS RasterToPolygon 常见的 ring self-intersection；记录原有效性、原面积、修复后面积（应相同）。不能默默改参考后说完全一致。
- 面积属性可能来自另一种投影：同一流域的属性面积与在另一 UTM 带下几何算出的面积可以相差约 1% 或更多；与同投影参考几何比，同时在注释说明原属性/投影差。**绝不拿不同投影的两个数直接算差距。**
- 参考可能配错出口：检查参考内 FlowAcc 最大像元（≈参考出口）、它的 FlowAcc 是否≈ `ref_area/像元面积`；再与站点出口比。若参考出口在站点下游很远、面积相差很多倍，先考虑错配，不是算法误差。可用参考出口做一次诊断 BFS：若与参考几何高度吻合，说明参考是那个出口的流域，而不是输入站点的流域。
- 多个站点流域可能嵌套（上游水库流域完全包含在下游水库流域内）：做两两交集；报告并集/重复；不要把它们当独立样本。

## 6. 常见失败与处理

| 现象 | 可能原因 | 处理 |
|---|---|---|
| BFS 像元数 ≠ FlowAcc+1 | FlowDir/FlowAcc 不匹配、窗口截断、FlowAcc 单位/含自身不同 | 停止，核查网格/run/既有等式；不要调参凑 |
| 窗口碰边/数据边 | 窗口不够/GeoTransform 错/数据未覆盖完整流域 | 继续自适应扩大；碰到 dataset 边就标 incomplete |
| 站点不在多边形内 | 吸附错支流、站点坐标偏到分水岭另一侧、用错坐标列 | 改用 flow 或核对坐标；绝不能将错就错 |
| Flow 吸附报无 StreamLink | 小流域低于阈值、FlowDir 断头、河道数据缺失 | `direct`（确认是实际出口）或低阈值河网；不要追下游主河 |
| 多边形 invalid | 栅格对角相连导致自交 | 使用 4 连通 Polygonize 后 GEOS Union（模板已做）；不要单用 8CONNECTED 无修复 |
| 参考多边形 invalid | ArcGIS RasterToPolygon 自相交 | MakeValid，记录修复；比较修复后面积 |
| 面积对不上但边界看似一样 | 投影/面积属性来源不同 | 统一 FlowDir CRS 后重算；注释原属性 |
| 参考与本次差很多 | 参考出口不是同一个、阈值/DEM 版本不同 | 做参考内最大 FlowAcc 诊断，再判断是不是数据版本问题 |
| 栅格特别大/内存不足 | 窗口过大或流域超大 | 控制窗口；分块/分幅/预裁剪；增加内存或换机器；不要静默截断 |
| 平坦区/水库/平原 | D8 流向不确定/人工渠道，DEM 河网与实际不符 | 明示局限，人工/更高分辨率/本地河网修正；结果只能称 DEM 地形流域 |

## 7. 模板输出字段速查

`extract_watersheds.py` summary：

`station_id, lon, lat, src_crs, point_x_flow, point_y_flow, outlet_x, outlet_y, outlet_row_1based, outlet_col_1based, snap_mode, snap_path_steps, snap_path_length_m, snap_distance_m, flowdir_at_outlet, flowacc_cells, basin_cells, area_km2, streamlink_id, on_streamlink, nearest_streamlink_id, nearest_stream_dist_m, nearest_stream_flowacc_cells, nearest_is_chosen_outlet, review_flag, window_rounds, window_touches_border, window_touches_dataset_edge, polygon_parts, validated, station_in_basin`

`validate_against_reference.py` 的 metrics CSV 包含上一节所有指标（`our_area_km2, ref_area_km2, area_diff_km2, area_rel_diff_pct, intersection_km2, union_km2, our_only_km2, ref_only_km2, symdiff_km2, iou_pct, ref_covered_by_ours_pct, ours_inside_ref_pct, hausdorff_boundary_m`），以及出口/像元/窗口检查字段。

## 8. QGIS MCP 衔接（可选）

- 本计算用 QGIS Python 的 `osgeo` 即可；MCP 是可选查看与自动化层。若 QGIS MCP 未配置，不要卡在配置上，先直接跑脚本。
- MCP 正常时：可用它加载输出 GPKG 图层、分类设色、设置标签/范围、渲染预览图、保存 `.qgz`；不要用 MCP 把全国源栅格整幅加进工程。
- MCP 工具名取决于 serverName，不要假定名字（如 `mcp__<name>__...`）。按运行时实际工具列表使用。
