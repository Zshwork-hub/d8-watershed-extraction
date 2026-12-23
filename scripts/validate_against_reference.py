#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Compare D8-derived upstream watersheds with supplied reference polygons.

Manifest CSV columns (header required):
  case_id, reference_path, snap_mode
and EITHER
  lon, lat                       (with --src-crs, default EPSG:4326)
OR
  point_path                     (any OGR point layer in its own CRS)

Optional columns:
  reference_layer                (layer name for multi-layer GeoPackage)
  src_crs                        (per-row input point CRS)
  point_layer                    (layer name for multi-layer point source)

snap_mode is 'direct' (default) for points already on the chosen outlet
cell / manually corrected points, or 'flow' to follow D8 FlowDir to the
first StreamLink cell.  The latter needs --streamlink.

All area comparisons are made in the FlowDir CRS (the authoritative grid).
Reference polygons are transformed to it if needed and MakeValid'ed when
invalid.  No path is hard-coded.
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
    return (
        re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(value)).strip(" .") or "case"
    )


def load_reference(path: str, layer_name: str | None, target_srs: osr.SpatialReference):
    ds = ogr.Open(path)
    if ds is None:
        raise FileNotFoundError(path)
    layer = ds.GetLayerByName(layer_name) if layer_name else ds.GetLayer(0)
    if layer is None:
        raise ValueError(f"reference layer not found in {path}: {layer_name}")
    srs = layer.GetSpatialRef()
    if srs is None:
        raise ValueError(f"reference has no CRS: {path}")
    srs = srs.Clone()
    srs.AutoIdentifyEPSG()
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    geom = None
    attr_area = None
    nfeat = 0
    for feat in layer:
        g = feat.GetGeometryRef()
        if g is None:
            continue
        nfeat += 1
        g = g.Clone()
        if geom is None:
            geom = g
        else:
            geom = geom.Union(g)
        if attr_area is None and feat.GetFieldIndex("面积") >= 0:
            v = feat.GetField("面积")
            if isinstance(v, (int, float)):
                attr_area = float(v)
    if geom is None:
        raise ValueError(f"reference layer has no geometry: {path}")
    if (srs.GetAuthorityCode(None) or "") != (target_srs.GetAuthorityCode(None) or ""):
        geom.Transform(osr.CoordinateTransformation(srs, target_srs))
    valid_before = bool(geom.IsValid())
    if not valid_before:
        geom = geom.MakeValid()
    return geom, {
        "reference_features": nfeat,
        "reference_valid_before_fix": int(valid_before),
        "reference_area_attr_km2": attr_area,
        "reference_original_epsg": srs.GetAuthorityCode(None),
        "reference_area_km2": float(geom.GetArea()) / 1e6,
    }


def load_point_source(
    row: dict,
    default_src_crs: osr.SpatialReference,
    srs_flow: osr.SpatialReference,
) -> tuple[float, float, float, float]:
    """Return (x_flow, y_flow, input_x, input_y)."""
    if row.get("lon") not in (None, "") and row.get("lat") not in (None, ""):
        ix, iy = float(row["lon"]), float(row["lat"])
        src = W.srs_from_input(row.get("src_crs") or default_src_crs)
        x, y = W.transform_xy(ix, iy, src, srs_flow)
        return x, y, ix, iy
    pp = (row.get("point_path") or "").strip()
    if not pp:
        raise ValueError("case has neither lon/lat nor point_path")
    ds = ogr.Open(pp)
    if ds is None:
        raise FileNotFoundError(pp)
    layer = ds.GetLayerByName(row["point_layer"]) if row.get("point_layer") else ds.GetLayer(0)
    if layer is None:
        raise ValueError("point layer not found")
    feat = layer.GetNextFeature()
    if feat is None:
        raise ValueError(f"point layer is empty: {pp}")
    g = feat.GetGeometryRef()
    if g.GetGeometryType() in (ogr.wkbPoint25D, ogr.wkbPoint):
        ix, iy = g.GetX(), g.GetY()
    else:
        c = g.Centroid()
        ix, iy = c.GetX(), c.GetY()
    src = layer.GetSpatialRef()
    if src is None:
        raise ValueError(f"point layer has no CRS: {pp}")
    src = src.Clone()
    src.AutoIdentifyEPSG()
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    x, y = W.transform_xy(ix, iy, src, srs_flow)
    return x, y, ix, iy


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--flowdir", required=True)
    p.add_argument("--flowacc", required=True)
    p.add_argument("--streamlink", default=None)
    p.add_argument("--manifest", required=True, help="CSV: case_id,reference_path,snap_mode + lon/lat or point_path")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--src-crs", default="EPSG:4326", help="CRS for manifest lon/lat columns")
    p.add_argument("--default-snap", choices=["direct", "flow"], default="direct")
    p.add_argument("--max-window-cells", type=int, default=300_000_000)
    p.add_argument("--candidate-radius-cells", type=int, default=30)
    args = p.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    mask_dir = os.path.join(args.out_dir, "masks")
    os.makedirs(mask_dir, exist_ok=True)
    gpkg_path = os.path.join(args.out_dir, "validation.gpkg")
    csv_path = os.path.join(args.out_dir, "validation_metrics.csv")
    json_path = os.path.join(args.out_dir, "validation_summary.json")
    diag_path = os.path.join(args.out_dir, "snap_candidates.csv")
    err_path = os.path.join(args.out_dir, "validation_errors.csv")
    for path in (gpkg_path, csv_path, json_path, diag_path, err_path):
        if os.path.exists(path):
            os.remove(path)

    fdir_ds = gdal.Open(args.flowdir)
    acc_ds = gdal.Open(args.flowacc)
    if fdir_ds is None or acc_ds is None:
        raise FileNotFoundError("Cannot open FlowDir/FlowAcc")
    if (fdir_ds.RasterXSize, fdir_ds.RasterYSize) != (acc_ds.RasterXSize, acc_ds.RasterYSize):
        raise ValueError("FlowDir and FlowAcc sizes differ")
    gt = fdir_ds.GetGeoTransform()
    if any(abs(a - b) > 1e-6 * max(1.0, abs(a)) for a, b in zip(gt, acc_ds.GetGeoTransform())):
        raise ValueError("FlowDir and FlowAcc geotransforms differ")
    projection = fdir_ds.GetProjection()
    srs_flow = W.srs_from_raster(fdir_ds)
    srs_default = W.srs_from_input(args.src_crs)
    fdir_b = fdir_ds.GetRasterBand(1)
    acc_b = acc_ds.GetRasterBand(1)
    sl_b = None
    if args.streamlink:
        sl_ds = gdal.Open(args.streamlink)
        sl_b = sl_ds.GetRasterBand(1)
    W_IMG, H_IMG = fdir_ds.RasterXSize, fdir_ds.RasterYSize

    with open(args.manifest, "r", encoding="utf-8-sig", newline="") as f:
        manifest = list(csv.DictReader(f))
    if not manifest:
        raise ValueError("empty manifest")

    records = []
    errors = []
    diag_rows = []
    for i, row in enumerate(manifest, 1):
        cid = str(row.get("case_id") or f"case_{i}").strip()
        try:
            mode = (row.get("snap_mode") or args.default_snap).strip().lower()
            if mode not in ("direct", "flow"):
                raise ValueError(f"unknown snap_mode {mode!r}")
            if mode == "flow" and sl_b is None:
                raise ValueError("snap_mode=flow needs --streamlink")
            x, y, ix, iy = load_point_source(row, srs_default, srs_flow)
            raw_r, raw_c = W.pixel_from_xy(gt, x, y)
            if not (0 <= raw_r < H_IMG and 0 <= raw_c < W_IMG):
                raise ValueError("station falls outside FlowDir raster")
            steps = 0
            plen = 0.0
            if mode == "flow":
                sn = W.follow_flow_to_stream(fdir_b, sl_b, raw_r, raw_c, gt)
                r, c = sn["row0"], sn["col0"]
                steps, plen, sl_id = sn["path_steps"], sn["path_length_m"], sn["streamlink_id"]
            else:
                r, c = raw_r, raw_c
                sl_id = None
                if sl_b is not None:
                    sv = int(sl_b.ReadAsArray(c, r, 1, 1)[0, 0])
                    nd = sl_b.GetNoDataValue()
                    if sv != nd and sv > 0:
                        sl_id = sv
            ox, oy = W.center_from_pixel(gt, r, c)
            acc_value = int(round(float(acc_b.ReadAsArray(c, r, 1, 1)[0, 0])))
            info = W.adaptive_upstream_window(
                fdir_b, r, c, flowacc_cells=acc_value, max_window_cells=args.max_window_cells
            )
            if not info["complete"]:
                raise ValueError("BFS touches dataset edge; cannot confirm completeness: %r" % info.get("edge_touch"))
            count = int(info["count"])
            if count != acc_value + 1:
                raise ValueError("BFS cells %d != FlowAcc+1 %d" % (count, acc_value + 1))
            mask_path = os.path.join(mask_dir, safe_name(cid) + "_computed_upstream_mask.tif")
            our_geom, meta = W.polygonize_mask(info["visited"], info["r0"], info["c0"], gt, projection, mask_path)
            ours_area = float(our_geom.GetArea())
            if abs(ours_area - count * abs(gt[1] * gt[5])) > 1.0:
                raise ValueError("polygon area != cell count * pixel area")
            sp = ogr.Geometry(ogr.wkbPoint); sp.AddPoint_2D(x, y)
            station_inside = bool(our_geom.Contains(sp))
            if not station_inside:
                raise ValueError("original point is not inside computed watershed")
            ref_geom, rmeta = load_reference(row.get("reference_path"), row.get("reference_layer"), srs_flow)
            metrics = W.compare_geometries(our_geom, ref_geom)
            rec = {
                "case_id": cid, "snap_mode": mode,
                "input_x": ix, "input_y": iy,
                "lon": float(row["lon"]) if row.get("lon") not in (None, "") else "",
                "lat": float(row["lat"]) if row.get("lat") not in (None, "") else "",
                "point_x_flow": x, "point_y_flow": y,
                "outlet_x": ox, "outlet_y": oy,
                "outlet_row_1based": r + 1, "outlet_col_1based": c + 1,
                "snap_path_steps": steps, "snap_path_length_m": plen,
                "snap_distance_m": math.hypot(ox - x, oy - y),
                "flowacc_cells": acc_value, "basin_cells": count,
                "our_area_km2": ours_area / 1e6,
                "streamlink_id": "" if sl_id is None else int(sl_id),
                "window_rounds": info["rounds"],
                "validated": 1, "station_inside": int(station_inside),
                **rmeta, **metrics,
            }
            rec["reference_valid_before_fix"] = rmeta["reference_valid_before_fix"]
            records.append({"rec": rec, "our_geom": our_geom, "ref_geom": ref_geom, "x": x, "y": y})
            if sl_b is not None:
                for rank, cand in enumerate(W.nearest_stream_candidates(sl_b, gt, x, y, radius_cells=args.candidate_radius_cells), 1):
                    cv = int(round(float(acc_b.ReadAsArray(cand["col0"], cand["row0"], 1, 1)[0, 0])))
                    diag_rows.append({"case_id": cid, "rank": rank, "streamlink_id": cand["streamlink_id"], "distance_m": round(cand["distance_m"], 3), "row_1based": cand["row0"] + 1, "col_1based": cand["col0"] + 1, "flowacc_cells": cv, "is_chosen_outlet": int(cand["row0"] == r and cand["col0"] == c)})
            print(
                "%s: %s, area=%.4f km2, ref=%.4f km2, diff=%+.4f km2 (%+.4f%%), IoU=%.4f%%, hausdorff=%s m"
                % (cid, mode, rec["our_area_km2"], rec["ref_area_km2"], rec["area_diff_km2"], rec["area_rel_diff_pct"], rec["iou_pct"], ("%.2f" % rec["hausdorff_boundary_m"]) if rec["hausdorff_boundary_m"] is not None else "n/a"),
                flush=True,
            )
        except Exception as e:
            errors.append({"case_id": cid, "error": str(e)})
            print("ERROR %s: %s" % (cid, e), file=sys.stderr, flush=True)

    if not records:
        raise RuntimeError("no validation case completed")

    out = ogr.GetDriverByName("GPKG").CreateDataSource(gpkg_path)
    ws = out.CreateLayer("computed_watersheds", srs_flow, ogr.wkbMultiPolygon)
    ws_fields = [
        ("case_id", ogr.OFTString), ("snap_mode", ogr.OFTString), ("lon", ogr.OFTReal), ("lat", ogr.OFTReal),
        ("outlet_x", ogr.OFTReal), ("outlet_y", ogr.OFTReal), ("outlet_row_1b", ogr.OFTInteger64), ("outlet_col_1b", ogr.OFTInteger64),
        ("flowacc_cells", ogr.OFTInteger64), ("basin_cells", ogr.OFTInteger64), ("area_km2", ogr.OFTReal), ("streamlink_id", ogr.OFTInteger64),
        ("validated", ogr.OFTInteger),
    ]
    for n, t in ws_fields:
        ws.CreateField(ogr.FieldDefn(n, t))
    for item in records:
        r = item["rec"]; f = ogr.Feature(ws.GetLayerDefn())
        for n, _ in ws_fields:
            v = {
                "case_id": r["case_id"], "snap_mode": r["snap_mode"], "lon": r["lon"] or None, "lat": r["lat"] or None,
                "outlet_x": r["outlet_x"], "outlet_y": r["outlet_y"], "outlet_row_1b": r["outlet_row_1based"], "outlet_col_1b": r["outlet_col_1based"],
                "flowacc_cells": r["flowacc_cells"], "basin_cells": r["basin_cells"], "area_km2": r["our_area_km2"], "validated": 1,
            }.get(n)
            if n == "streamlink_id":
                if r["streamlink_id"] == "": f.SetFieldNull(n)
                else: f.SetField(n, int(r["streamlink_id"]))
            elif v is not None:
                f.SetField(n, v)
        f.SetGeometry(item["our_geom"]); ws.CreateFeature(f)

    ref_layer = out.CreateLayer("reference_watersheds", srs_flow, ogr.wkbMultiPolygon)
    for n, t in [("case_id", ogr.OFTString), ("area_km2", ogr.OFTReal), ("valid_before_fix", ogr.OFTInteger), ("attr_area_km2", ogr.OFTReal)]:
        ref_layer.CreateField(ogr.FieldDefn(n, t))
    for item in records:
        r = item["rec"]; g = item["ref_geom"]
        if g.GetGeometryType() == ogr.wkbPolygon:
            mg = ogr.Geometry(ogr.wkbMultiPolygon); mg.AddGeometry(g); g = mg
        f = ogr.Feature(ref_layer.GetLayerDefn()); f.SetField("case_id", r["case_id"]); f.SetField("area_km2", r["reference_area_km2"]); f.SetField("valid_before_fix", r["reference_valid_before_fix"])
        if r["reference_area_attr_km2"] is not None: f.SetField("attr_area_km2", r["reference_area_attr_km2"])
        f.SetGeometry(g); ref_layer.CreateFeature(f)

    pt = out.CreateLayer("computed_outlet_points", srs_flow, ogr.wkbPoint)
    for n, t in [("case_id", ogr.OFTString), ("row_1b", ogr.OFTInteger64), ("col_1b", ogr.OFTInteger64), ("flowacc_cells", ogr.OFTInteger64)]:
        pt.CreateField(ogr.FieldDefn(n, t))
    for item in records:
        r = item["rec"]; f = ogr.Feature(pt.GetLayerDefn()); f.SetField("case_id", r["case_id"]); f.SetField("row_1b", r["outlet_row_1based"]); f.SetField("col_1b", r["outlet_col_1based"]); f.SetField("flowacc_cells", r["flowacc_cells"])
        pg = ogr.Geometry(ogr.wkbPoint); pg.AddPoint_2D(r["outlet_x"], r["outlet_y"]); f.SetGeometry(pg); pt.CreateFeature(f)
    out = None

    field_order = list(records[0]["rec"].keys())
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=field_order); w.writeheader(); w.writerows([it["rec"] for it in records])
    with open(diag_path, "w", newline="", encoding="utf-8-sig") as f:
        cols = ["case_id", "rank", "streamlink_id", "distance_m", "row_1based", "col_1based", "flowacc_cells", "is_chosen_outlet"]
        w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(diag_rows)
    with open(err_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["case_id", "error"]); w.writeheader(); w.writerows(errors)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"flowdir": args.flowdir, "flowacc": args.flowacc, "streamlink": args.streamlink or "", "manifest": args.manifest, "crs": "FlowDir CRS (EPSG %s)" % srs_flow.GetAuthorityCode(None), "results": [it["rec"] for it in records], "errors": errors, "warnings": ["Reference polygons are transformed to FlowDir CRS for area comparison; areas in different projections are not directly comparable.", "For snap_mode=flow, inspect snap_candidates.csv near confluences; nearest Euclidean channel may belong to another branch."]}, f, ensure_ascii=False, indent=2)
    print("WROTE", gpkg_path, csv_path, json_path)
    if errors:
        print("WARNING: %d case(s) failed; see %s" % (len(errors), err_path), file=sys.stderr)


if __name__ == "__main__":
    main()
