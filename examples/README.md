# 输入示例

> 所有示例坐标、站号、路径均为明显虚构的占位值，不代表任何真实站点或数据。

`stations.example.csv` 是 `extract_watersheds.py --stations` 的最小格式：`station_id,lon,lat`。

`validation_manifest.example.csv` 是 `validate_against_reference.py --manifest` 的一种格式：`case_id,lon,lat,reference_path,snap_mode`。路径是占位符，必须替换。还支持：

- `point_path`：用 OGR 点图层代替 `lon,lat`（其自带 CRS 优先；可加 `point_layer`）。
- `reference_layer`：参考是多图层 GPKG 时指定图层名。
- `src_crs`：按行覆盖 `--src-crs`。
- `snap_mode`：`direct` 或 `flow`（`flow` 需要 `--streamlink`）。

示例里的 `<REFERENCE_A.gpkg>`、`<REFERENCE_B.gpkg>` 需要替换为本地参考文件路径；`snap_mode=flow` 的那行还需要给 `validate_against_reference.py` 传 `--streamlink`。

`snap_mode` 的选择：

- `direct`：站点坐标已落在出口/河道像元上，或水库坝址/确认的出口。小流域没有 StreamLink 像元时也应使用它。
- `flow`：站点未在河道上；从站点沿 FlowDir 下泄到首个 StreamLink 河道像元作为出口（不取欧氏最近）。
