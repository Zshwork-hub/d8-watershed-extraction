#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Extract upstream watersheds for a CSV of station lon/lat points.

Example (all paths are arguments; nothing is machine-specific):

  python extract_watersheds.py \
    --flowdir <FLOWDIR_TIF> --flowacc <FLOWACC_TIF> --streamlink <STREAMLINK_TIF> \
    --stations <STATIONS.csv> --id-col station_id --lon-col lon --lat-col lat \
    --src-crs EPSG:4326 --snap direct --out-dir <OUT_DIR>

--snap direct : station pixel itself is the outlet (manually corrected
                stations, reservoir/dam points, or headwater basins).
--snap flow   : station is off-channel; follow FlowDir to the first valid
                StreamLink cell and use that as the outlet.  Requires
                --streamlink.  Always review a snap_candidates CSV for these
                stations, especially near confluences.

The script never uses the Euclidean-nearest river as an automatic snap.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import time

import numpy as np
from osgeo import gdal, ogr, osr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import d8_watershed_lib as W  # noqa: E402


def safe_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value)).strip(" .")
    return value or "station"


def read_csv(path: str) -> tuple[list[dict], list[str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"no header row in {path}")
        field_map = {h.strip(): h for h in reader.fieldnames if h is not None}
        return list(reader), list(field_map)


def approx_same_gt(a, b, tol=1e-6) -> bool:
    return all(abs(float(x) - float(y)) <= tol * max(1.0, abs(float(y))) for x, y in zip(a, b))


def add_fields(layer, fields):
    for name, kind in fields:
        layer.CreateField(ogr.FieldDefn(name, kind))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--flowdir", required=True, help="D8 FlowDir GeoTIFF (ArcGIS codes 1..128)")
    p.add_argument("--flowacc", required=True, help="FlowAccumulation GeoTIFF (upstream cell counts)")
    p.add_argument("--streamlink", default=None, help="Optional StreamLink raster (for --snap flow and diagnostics)")
    p.add_argument("--stations", required=True, help="CSV with station id and lon/lat columns")
    p.add_argument("--id-col", default=None, help="Station id column (default: first column)")
    p.add_argument("--lon-col", default="lon")
    p.add_argument("--lat-col", default="lat")
    p.add_argument("--src-crs", default="EPSG:4326", help="CRS of the stations CSV lon/lat (default EPSG:4326)")
    p.add_argument("--snap", choices=["direct", "flow"], default="direct")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--max-window-cells", type=int, default=300_000_000)
    p.add_argument("--candidate-radius-cells", type=int, default=30, help="Radius for StreamLink candidate diagnostics")
    p.add_argument("--candidate-count", type=int, default=8)
    args = p.parse_args()

    if args.snap == "flow" and not args.streamlink:
        p.error("--snap flow requires --streamlink")

    os.makedirs(args.out_dir, exist_ok=True)
    mask_dir = os.path.join(args.out_dir, "masks")
    os.makedirs(mask_dir, exist_ok=True)
    gpkg_path = os.path.join(args.out_dir, "upstream_watersheds.gpkg")
    csv_path = os.path.join(args.out_dir, "upstream_watersheds_summary.csv")
    json_path = os.path.join(args.out_dir, "upstream_watersheds_run.json")
    diag_path = os.path.join(args.out_dir, "snap_candidates.csv")
    err_path = os.path.join(args.out_dir, "extraction_errors.csv")
    for path in (gpkg_path, csv_path, json_path, diag_path, err_path):
        if os.path.exists(path):
            os.remove(path)

    fdir_ds = gdal.Open(args.flowdir)
    acc_ds = gdal.Open(args.flowacc)
    if fdir_ds is None or acc_ds is None:
        raise FileNotFoundError("Cannot open FlowDir or FlowAcc raster")
    if (fdir_ds.RasterXSize, fdir_ds.RasterYSize) != (acc_ds.RasterXSize, acc_ds.RasterYSize):
        raise ValueError("FlowDir and FlowAcc do not have the same raster size")
    gt = fdir_ds.GetGeoTransform()
    if not approx_same_gt(gt, acc_ds.GetGeoTransform()):
        raise ValueError("FlowDir and FlowAcc geotransforms are not aligned")
    projection = fdir_ds.GetProjection()
    srs_flow = W.srs_from_raster(fdir_ds)
    src_srs = W.srs_from_input(args.src_crs)
    src_projection = src_srs.ExportToWkt()
    W_IMG, H_IMG = fdir_ds.RasterXSize, fdir_ds.RasterYSize
    fdir_b = fdir_ds.GetRasterBand(1)
    acc_b = acc_ds.GetRasterBand(1)
    sl_b = None
    if args.streamlink:
        sl_ds = gdal.Open(args.streamlink)
        if sl_ds is None:
            raise FileNotFoundError(args.streamlink)
        if (sl_ds.RasterXSize, sl_ds.RasterYSize) != (W_IMG, H_IMG) or not approx_same_gt(sl_ds.GetGeoTransform(), gt):
            raise ValueError("StreamLink is not on the same grid as FlowDir")
        sl_b = sl_ds.GetRasterBand(1)

    rows, headers = read_csv(args.stations)
    low = {h.lower(): h for h in headers}
    id_col = args.id_col or headers[0]
    if id_col not in headers:
        raise ValueError(f"id column {id_col!r} not in {headers}")
    for name in (args.lon_col, args.lat_col):
        if name not in headers:
            raise ValueError(f"column {name!r} not in {headers}; set --lon-col/--lat-col")
    lon_col = args.lon_col
    lat_col = args.lat_col

    records = []
    errors = []
    diag_rows = []
    field_names = [
        "station_id", "lon", "lat", "src_crs", "point_x_flow", "point_y_flow",
        "outlet_x", "outlet_y", "outlet_row_1based", "outlet_col_1based",
        "snap_mode", "snap_path_steps", "snap_path_length_m", "snap_distance_m",
        "flowdir_at_outlet", "flowacc_cells", "basin_cells", "area_km2",
        "streamlink_id", "on_streamlink", "nearest_streamlink_id", "nearest_stream_dist_m",
        "nearest_stream_flowacc_cells", "nearest_is_chosen_outlet", "review_flag",
        "window_rounds", "window_touches_border", "window_touches_dataset_edge",
        "polygon_parts", "validated", "station_in_basin",
    ]

    for i, row in enumerate(rows, 1):
        sid = str(row.get(id_col, "")).strip() or f"station_{i}"
        try:
            lon = float(row[lon_col])
            lat = float(row[lat_col])
            x, y = W.transform_xy(lon, lat, src_srs, srs_flow)
            raw_r, raw_c = W.pixel_from_xy(gt, x, y)
            if not (0 <= raw_r < H_IMG and 0 <= raw_c < W_IMG):
                raise ValueError(f"station ({lon},{lat}) maps outside FlowDir raster (row={raw_r}, col={raw_c})")
            t0 = time.time()
            snap_steps = 0
            snap_len = 0.0
            if args.snap == "flow":
                snapped = W.follow_flow_to_stream(fdir_b, sl_b, raw_r, raw_c, gt)
                r, c = snapped["row0"], snapped["col0"]
                snap_steps = snapped["path_steps"]
                snap_len = snapped["path_length_m"]
                sl_id = snapped["streamlink_id"]
            else:
                r, c = raw_r, raw_c
                sl_val = int(sl_b.ReadAsArray(c, r, 1, 1)[0, 0]) if sl_b is not None else None
                sl_nd = sl_b.GetNoDataValue() if sl_b is not None else None
                sl_id = (
                    sl_val
                    if (sl_b is not None and sl_val != sl_nd and sl_val > 0)
                    else None
                )
            ox, oy = W.center_from_pixel(gt, r, c)
            snap_distance = math.hypot(ox - x, oy - y)
            acc_value = int(round(float(acc_b.ReadAsArray(c, r, 1, 1)[0, 0])))
            fd_value = int(fdir_b.ReadAsArray(c, r, 1, 1)[0, 0])
            info = W.adaptive_upstream_window(
                fdir_b, r, c, flowacc_cells=acc_value, max_window_cells=args.max_window_cells
            )
            if not info["complete"]:
                raise ValueError(
                    "BFS still touches the window border at the dataset edge; "
                    "clip/extend the rasters or supply a validated window. "
                    "edge_touch=%r" % info.get("edge_touch")
                )
            count = int(info["count"])
            if acc_value < 0:
                raise ValueError("negative FlowAcc value at outlet")
            if count != acc_value + 1:
                raise ValueError(
                    "BFS cells %d != FlowAcc+1 %d at outlet pixel (%d,%d); check that FlowDir "
                    "and FlowAcc come from the same hydrology run."
                    % (count, acc_value + 1, r + 1, c + 1)
                )
            mask_path = os.path.join(mask_dir, safe_name(sid) + "_upstream_mask.tif")
            geom, meta = W.polygonize_mask(
                info["visited"], info["r0"], info["c0"], gt, projection, mask_path
            )
            area_m2 = float(geom.GetArea())
            cell_area = abs(gt[1] * gt[5])
            if abs(area_m2 - count * cell_area) > 1.0:
                raise ValueError("polygon area != basin_cells * cell_area")
            stpt = ogr.Geometry(ogr.wkbPoint)
            stpt.AddPoint_2D(x, y)
            station_inside = bool(geom.Contains(stpt))
            if not station_inside:
                raise ValueError("station point is not inside the computed watershed (wrong outlet?)")
            rec = {
                "station_id": sid,
                "lon": lon,
                "lat": lat,
                "src_crs": args.src_crs,
                "point_x_flow": x,
                "point_y_flow": y,
                "outlet_x": ox,
                "outlet_y": oy,
                "outlet_row_1based": r + 1,
                "outlet_col_1based": c + 1,
                "snap_mode": args.snap,
                "snap_path_steps": snap_steps,
                "snap_path_length_m": snap_len,
                "snap_distance_m": snap_distance,
                "flowdir_at_outlet": fd_value,
                "flowacc_cells": acc_value,
                "basin_cells": count,
                "area_km2": area_m2 / 1e6,
                "streamlink_id": "" if sl_id is None else int(sl_id),
                "on_streamlink": int(sl_id is not None),
                "nearest_streamlink_id": "",
                "nearest_stream_dist_m": "",
                "nearest_stream_flowacc_cells": "",
                "nearest_is_chosen_outlet": "",
                "review_flag": 0,
                "window_rounds": info["rounds"],
                "window_touches_border": 0,
                "window_touches_dataset_edge": 0,
                "polygon_parts": meta["polygon_parts"],
                "validated": 1,
                "station_in_basin": 1,
            }
            records.append(
                {"rec": rec, "geom": geom, "x": x, "y": y, "lon": lon, "lat": lat}
            )
            # Snap candidate diagnostics (never used to change the requested snap).
            if sl_b is not None:
                cands = W.nearest_stream_candidates(
                    sl_b, gt, x, y,
                    radius_cells=args.candidate_radius_cells,
                    max_unique_ids=args.candidate_count,
                )
                for rank, cand in enumerate(cands, 1):
                    cv = int(round(float(acc_b.ReadAsArray(cand["col0"], cand["row0"], 1, 1)[0, 0])))
                    diag_rows.append(
                        {
                            "station_id": sid,
                            "rank": rank,
                            "streamlink_id": cand["streamlink_id"],
                            "distance_m": round(cand["distance_m"], 3),
                            "row_1based": cand["row0"] + 1,
                            "col_1based": cand["col0"] + 1,
                            "flowacc_cells": cv,
                            "implied_area_km2": round((cv + 1) * cell_area / 1e6, 4),
                            "is_chosen_outlet": int(
                                cand["row0"] == r and cand["col0"] == c
                            ),
                        }
                    )
                if cands:
                    near = cands[0]
                    ncv = int(round(float(acc_b.ReadAsArray(near["col0"], near["row0"], 1, 1)[0, 0])))
                    same_cell = int(near["row0"] == r and near["col0"] == c)
                    rec["nearest_streamlink_id"] = int(near["streamlink_id"])
                    rec["nearest_stream_dist_m"] = near["distance_m"]
                    rec["nearest_stream_flowacc_cells"] = ncv
                    rec["nearest_is_chosen_outlet"] = same_cell
                    # Flag all cases where the Euclidean-nearest valid StreamLink
                    # cell is not the outlet actually used; a flow-mode snap will
                    # usually be flagged and should be reviewed near confluences.
                    rec["review_flag"] = int(not same_cell)
                    if not same_cell:
                        diag_rows.append(
                            {
                                "station_id": sid,
                                "rank": "",
                                "streamlink_id": "" if sl_id is None else int(sl_id),
                                "distance_m": round(snap_distance, 3),
                                "row_1based": r + 1,
                                "col_1based": c + 1,
                                "flowacc_cells": acc_value,
                                "implied_area_km2": round(area_m2 / 1e6, 4),
                                "is_chosen_outlet": 1,
                            }
                        )
            print(
                "%s: outlet (%d,%d), FlowAcc=%d, basin_cells=%d, area=%.4f km2, "
                "snap=%s, streamlink=%s, %.1fs"
                % (sid, r + 1, c + 1, acc_value, count, area_m2 / 1e6, args.snap, rec["streamlink_id"], time.time() - t0),
                flush=True,
            )
        except Exception as e:
            errors.append({"station_id": sid, "error": str(e)})
            print("ERROR %s: %s" % (sid, e), file=sys.stderr, flush=True)

    if not records:
        raise RuntimeError("no station was extracted; see errors printed above")

    # GeoPackage layers
    out = ogr.GetDriverByName("GPKG").CreateDataSource(gpkg_path)
    ws = out.CreateLayer("upstream_watersheds", srs_flow, ogr.wkbMultiPolygon)
    for name in field_names:
        typ = ogr.OFTReal if name in {
            "lon", "lat", "point_x_flow", "point_y_flow", "outlet_x", "outlet_y",
            "snap_path_length_m", "snap_distance_m", "area_km2", "nearest_stream_dist_m"
        } else ogr.OFTInteger64 if name in {"flowacc_cells", "basin_cells", "streamlink_id", "nearest_streamlink_id", "nearest_stream_flowacc_cells"} else ogr.OFTString if name in {"station_id", "src_crs", "snap_mode"} else ogr.OFTInteger
        ws.CreateField(ogr.FieldDefn(name, typ))
    for item in records:
        rec = item["rec"]
        f = ogr.Feature(ws.GetLayerDefn())
        for name in field_names:
            if rec[name] == "":
                f.SetFieldNull(name)
            else:
                f.SetField(name, rec[name])
        f.SetGeometry(item["geom"])
        ws.CreateFeature(f)

    op = out.CreateLayer("outlet_points", srs_flow, ogr.wkbPoint)
    for name, typ in [("station_id", ogr.OFTString), ("outlet_x", ogr.OFTReal), ("outlet_y", ogr.OFTReal), ("row_1b", ogr.OFTInteger64), ("col_1b", ogr.OFTInteger64), ("flowacc_cells", ogr.OFTInteger64), ("area_km2", ogr.OFTReal)]:
        op.CreateField(ogr.FieldDefn(name, typ))
    for item in records:
        rec = item["rec"]
        f = ogr.Feature(op.GetLayerDefn())
        f.SetField("station_id", rec["station_id"]); f.SetField("outlet_x", rec["outlet_x"]); f.SetField("outlet_y", rec["outlet_y"])
        f.SetField("row_1b", rec["outlet_row_1based"]); f.SetField("col_1b", rec["outlet_col_1based"])
        f.SetField("flowacc_cells", rec["flowacc_cells"]); f.SetField("area_km2", rec["area_km2"])
        pg = ogr.Geometry(ogr.wkbPoint); pg.AddPoint_2D(rec["outlet_x"], rec["outlet_y"]); f.SetGeometry(pg); op.CreateFeature(f)

    st = out.CreateLayer("station_points_input", src_srs, ogr.wkbPoint)
    for name, typ in [("station_id", ogr.OFTString), ("lon", ogr.OFTReal), ("lat", ogr.OFTReal)]:
        st.CreateField(ogr.FieldDefn(name, typ))
    for item in records:
        rec = item["rec"]
        f = ogr.Feature(st.GetLayerDefn())
        f.SetField("station_id", rec["station_id"]); f.SetField("lon", rec["lon"]); f.SetField("lat", rec["lat"])
        pg = ogr.Geometry(ogr.wkbPoint); pg.AddPoint_2D(rec["lon"], rec["lat"]); f.SetGeometry(pg); st.CreateFeature(f)
    out = None

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=field_names)
        writer.writeheader()
        for item in records:
            writer.writerow(item["rec"])
    with open(diag_path, "w", newline="", encoding="utf-8-sig") as f:
        cols = ["station_id", "rank", "streamlink_id", "distance_m", "row_1based", "col_1based", "flowacc_cells", "implied_area_km2", "is_chosen_outlet"]
        w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(diag_rows)
    with open(err_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["station_id", "error"]); w.writeheader(); w.writerows(errors)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "flowdir": args.flowdir, "flowacc": args.flowacc, "streamlink": args.streamlink or "",
                "stations_csv": args.stations, "snap_mode": args.snap, "flow_crs_epsg": srs_flow.GetAuthorityCode(None),
                "method": "flow-consistent or direct outlet + reverse D8 BFS in adaptive window; cells == FlowAcc + 1; boundary not touched",
                "warnings": [
                    "Under the original StreamLink threshold (FlowAcc>=10000), small basins may have no StreamLink cell. Use --snap direct only when the station is already a real outlet/dam point.",
                    "For --snap flow stations, inspect snap_candidates.csv when near a confluence; nearest Euclidean stream cells can belong to another branch."
                ],
                "results": [item["rec"] for item in records], "errors": errors,
            }, f, ensure_ascii=False, indent=2,
        )
    print("WROTE", gpkg_path, csv_path, json_path)
    if errors:
        print("WARNING: %d station(s) failed; see %s" % (len(errors), err_path), file=sys.stderr)


if __name__ == "__main__":
    main()
