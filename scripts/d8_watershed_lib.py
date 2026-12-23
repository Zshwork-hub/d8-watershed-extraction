#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Portable GDAL/numpy helpers for D8 upstream-watershed extraction.

No paths, CRS codes, thresholds or station names are hard-coded here.
The caller supplies the FlowDir/FlowAcc/StreamLink paths and the
outlet locations.  All rasters are assumed to be on the same grid; the
FlowDir raster is the grid/CRS authority.

Requires: GDAL (osgeo), numpy.  shapely is optional and only adds the
Hausdorff boundary metric.
"""

from __future__ import annotations

import math
import os
from typing import Any

import numpy as np
from osgeo import gdal, ogr, osr

gdal.UseExceptions()
ogr.UseExceptions()

# ArcGIS D8 direction code -> downstream (row delta, column delta).
# Codes: 1 E, 2 SE, 4 S, 8 SW, 16 W, 32 NW, 64 N, 128 NE.
D8_DIRS = {
    1: (0, 1),
    2: (1, 1),
    4: (1, 0),
    8: (1, -1),
    16: (0, -1),
    32: (-1, -1),
    64: (-1, 0),
    128: (-1, 1),
}


def srs_from_raster(ds: gdal.Dataset) -> osr.SpatialReference:
    s = ds.GetSpatialRef()
    if s is None:
        raise ValueError("Raster has no CRS; set one before extracting watersheds.")
    s = s.Clone()
    s.AutoIdentifyEPSG()
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def srs_from_input(value: Any) -> osr.SpatialReference:
    """Accept a SpatialReference, WKT, PROJ string or 'EPSG:xxxx'."""
    if isinstance(value, osr.SpatialReference):
        s = value.Clone()
    else:
        s = osr.SpatialReference()
        s.SetFromUserInput(str(value))
        s.AutoIdentifyEPSG()
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def transform_xy(x: float, y: float, src_srs: osr.SpatialReference, dst_srs: osr.SpatialReference) -> tuple[float, float]:
    ct = osr.CoordinateTransformation(srs_from_input(src_srs), srs_from_input(dst_srs))
    out = ct.TransformPoint(float(x), float(y))
    return float(out[0]), float(out[1])


def pixel_from_xy(gt: tuple, x: float, y: float) -> tuple[int, int]:
    """Return zero-based (row, col) of the pixel containing x/y."""
    col = int(math.floor((x - gt[0]) / gt[1]))
    row = int(math.floor((y - gt[3]) / gt[5]))
    return row, col


def center_from_pixel(gt: tuple, row: int, col: int) -> tuple[float, float]:
    return gt[0] + (col + 0.5) * gt[1], gt[3] + (row + 0.5) * gt[5]


def upstream_mask(flow: np.ndarray, out_row: int, out_col: int):
    """Return (bool mask, BFS layer count) of all cells draining to an outlet.

    Traverse *against* the D8 arrows: a neighbour is upstream of the current
    cell iff the neighbour's arrow points at the current cell.  The mask
    includes the outlet itself.
    """
    height, width = flow.shape
    visited = np.zeros((height, width), dtype=bool)
    visited[out_row, out_col] = True
    frontier = np.array([[out_row, out_col]], dtype=np.int32)
    layers = 0
    while frontier.size:
        layers += 1
        ys = frontier[:, 0]
        xs = frontier[:, 1]
        nxt = []
        for code, (dr, dc) in D8_DIRS.items():
            # Candidate upstream neighbour that would point to (ys, xs).
            ny = ys - dr
            nx = xs - dc
            inside = (ny >= 0) & (ny < height) & (nx >= 0) & (nx < width)
            if not inside.any():
                continue
            ny = ny[inside]
            nx = nx[inside]
            good = (flow[ny, nx] == code) & (~visited[ny, nx])
            if good.any():
                ny = ny[good]
                nx = nx[good]
                visited[ny, nx] = True
                nxt.append(np.column_stack((ny, nx)))
        frontier = (
            np.concatenate(nxt, axis=0)
            if nxt
            else np.empty((0, 2), dtype=np.int32)
        )
    return visited, layers


def adaptive_upstream_window(
    flow_band: gdal.Band,
    outlet_row: int,
    outlet_col: int,
    flowacc_cells: int | None = None,
    initial_half: int | None = None,
    max_window_cells: int = 300_000_000,
) -> dict:
    """Reverse BFS in an adaptively widened window around the outlet.

    The initial half-size is comfortably related to sqrt(FlowAcc+1), then
    only the sides whose frontier touches the window edge are expanded.
    The final window does not touch any edge, so the result is complete.

    Returns a dict with ``visited``, ``r0``, ``c0``, ``r1``, ``c1``,
    ``complete``, ``rounds`` and ``count``.  If the search reaches the
    dataset edge, ``complete`` is False and the caller should report this
    instead of treating the result as a closed watershed.
    """
    height, width = flow_band.YSize, flow_band.XSize
    if initial_half is None:
        if flowacc_cells is not None:
            initial_half = max(
                32, int(math.ceil(math.sqrt(max(int(flowacc_cells) + 1, 1)) * 0.75))
            )
        else:
            initial_half = 256

    top = outlet_row - initial_half
    bottom = outlet_row + initial_half
    left = outlet_col - initial_half
    right = outlet_col + initial_half
    rounds = 0
    while True:
        rounds += 1
        r0 = max(0, int(top))
        r1 = min(height - 1, int(bottom))
        c0 = max(0, int(left))
        c1 = min(width - 1, int(right))
        window_cells = (r1 - r0 + 1) * (c1 - c0 + 1)
        if window_cells > max_window_cells:
            raise MemoryError(
                "window would be %d cells (> max_window_cells=%d); use a smaller "
                "outlet, a tile/clip workflow, or raise the limit explicitly."
                % (window_cells, max_window_cells)
            )
        flow = flow_band.ReadAsArray(c0, r0, c1 - c0 + 1, r1 - r0 + 1)
        visited, layers = upstream_mask(flow, outlet_row - r0, outlet_col - c0)
        del flow
        count = int(visited.sum())
        top_touch = bool(visited[0, :].any())
        bottom_touch = bool(visited[-1, :].any())
        left_touch = bool(visited[:, 0].any())
        right_touch = bool(visited[:, -1].any())
        touches = top_touch or bottom_touch or left_touch or right_touch
        info = {
            "r0": r0,
            "c0": c0,
            "r1": r1,
            "c1": c1,
            "rounds": rounds,
            "count": count,
            "bfs_layers": layers,
            "window_cells": window_cells,
            "complete": not touches,
            "edge_touch": None,
        }
        if not touches:
            info["visited"] = visited
            return info
        dataset_edge = (
            (top_touch and r0 == 0)
            or (bottom_touch and r1 == height - 1)
            or (left_touch and c0 == 0)
            or (right_touch and c1 == width - 1)
        )
        if dataset_edge:
            info["edge_touch"] = {
                "top": bool(top_touch and r0 == 0),
                "bottom": bool(bottom_touch and r1 == height - 1),
                "left": bool(left_touch and c0 == 0),
                "right": bool(right_touch and c1 == width - 1),
            }
            info["visited"] = visited
            return info
        # Grow only the sides whose visited frontier reached the border.
        dh = max(64, (r1 - r0 + 1) // 2)
        dw = max(64, (c1 - c0 + 1) // 2)
        if top_touch:
            top = r0 - dh
        if bottom_touch:
            bottom = r1 + dh
        if left_touch:
            left = c0 - dw
        if right_touch:
            right = c1 + dw
        if rounds > 30:
            raise RuntimeError("window still touches border after 30 expansions")


def follow_flow_to_stream(
    flow_band: gdal.Band,
    stream_band: gdal.Band,
    start_row: int,
    start_col: int,
    gt: tuple,
    max_steps: int = 1_000_000,
) -> dict:
    """Follow D8 arrows downstream from a station pixel to the first channel.

    This is the flow-consistent alternative to a Euclidean nearest-channel
    snap.  It raises ValueError with guidance when no StreamLink cell is
    reached (common for basins below the original StreamLink threshold).
    """
    nodata = stream_band.GetNoDataValue()
    r, c = int(start_row), int(start_col)
    h, w = flow_band.YSize, flow_band.XSize
    path_length_m = 0.0
    for steps in range(int(max_steps) + 1):
        sv = stream_band.ReadAsArray(c, r, 1, 1)
        sv = int(sv[0, 0])
        if sv != nodata and sv > 0:
            cx, cy = center_from_pixel(gt, r, c)
            return {
                "row0": r,
                "col0": c,
                "x": cx,
                "y": cy,
                "streamlink_id": sv,
                "path_steps": steps,
                "path_length_m": path_length_m,
            }
        fv = int(flow_band.ReadAsArray(c, r, 1, 1)[0, 0])
        if fv not in D8_DIRS:
            raise ValueError(
                "FlowDir is %r at pixel (%d,%d) before a StreamLink cell was reached. "
                "The point may be at a sink/nodata, or this basin is below the "
                "StreamLink threshold. If the point is already a manually corrected "
                "outlet (e.g. a dam), use --snap direct; otherwise supply a "
                "lower-threshold channel raster." % (fv, r + 1, c + 1)
            )
        dr, dc = D8_DIRS[fv]
        nr, nc = r + dr, c + dc
        if not (0 <= nr < h and 0 <= nc < w):
            raise ValueError("FlowDir path leaves the raster before hitting a StreamLink cell.")
        path_length_m += abs(gt[1]) * (math.sqrt(2.0) if dr and dc else 1.0)
        r, c = nr, nc
    raise ValueError(
        "No StreamLink cell reached in %d steps. This basin may be below the "
        "StreamLink threshold: use --snap direct when the point is already the "
        "desired outlet, or supply a lower-threshold channel raster." % max_steps
    )


def nearest_stream_candidates(
    stream_band: gdal.Band,
    gt: tuple,
    x: float,
    y: float,
    radius_cells: int = 40,
    max_unique_ids: int = 8,
) -> list[dict]:
    """Nearest StreamLink cell for each distinct stream id within a radius.

    For diagnostics only.  Near a confluence, several ids can be close in
    Euclidean distance; never pick the Euclidean nearest blindly.
    """
    nodata = stream_band.GetNoDataValue()
    px = int(math.floor((x - gt[0]) / gt[1]))
    py = int(math.floor((y - gt[3]) / gt[5]))
    h, w = stream_band.YSize, stream_band.XSize
    c0 = max(0, px - int(radius_cells))
    c1 = min(w - 1, px + int(radius_cells))
    r0 = max(0, py - int(radius_cells))
    r1 = min(h - 1, py + int(radius_cells))
    if c1 < c0 or r1 < r0:
        return []
    arr = stream_band.ReadAsArray(c0, r0, c1 - c0 + 1, r1 - r0 + 1)
    rr, cc = np.nonzero((arr != nodata) & (arr > 0))
    if not rr.size:
        return []
    absr = r0 + rr
    absc = c0 + cc
    xs = gt[0] + (absc + 0.5) * gt[1]
    ys = gt[3] + (absr + 0.5) * gt[5]
    dist = np.hypot(xs - x, ys - y)
    ids = arr[rr, cc].astype(np.int64)
    out = []
    for sid in np.unique(ids):
        sel = ids == sid
        k = int(np.argmin(np.where(sel, dist, np.inf)))
        out.append(
            {
                "streamlink_id": int(sid),
                "distance_m": float(dist[k]),
                "row0": int(absr[k]),
                "col0": int(absc[k]),
                "x": float(xs[k]),
                "y": float(ys[k]),
            }
        )
    out.sort(key=lambda d: d["distance_m"])
    return out[: int(max_unique_ids)]


def polygonize_mask(
    visited: np.ndarray,
    r0: int,
    c0: int,
    gt: tuple,
    projection: str,
    mask_path: str | None = None,
) -> tuple[ogr.Geometry, dict]:
    """Polygonize a BFS mask, union 4-connected parts, return a valid MultiPolygon.

    If ``mask_path`` is given it is also written as 0/255 GeoTIFF in the
    original raster grid.
    """
    ys, xs = np.nonzero(visited)
    if not ys.size:
        raise ValueError("empty mask cannot be polygonized")
    h, w = visited.shape
    row_min = r0 + int(ys.min())
    row_max = r0 + int(ys.max())
    col_min = c0 + int(xs.min())
    col_max = c0 + int(xs.max())
    pr0 = max(0, row_min - 1)
    pr1 = min(r0 + h - 1, row_max + 1)
    pc0 = max(0, col_min - 1)
    pc1 = min(c0 + w - 1, col_max + 1)
    local = visited[pr0 - r0 : pr1 - r0 + 1, pc0 - c0 : pc1 - c0 + 1]
    local_gt = (
        gt[0] + pc0 * gt[1],
        gt[1],
        gt[2],
        gt[3] + pr0 * gt[5],
        gt[4],
        gt[5],
    )
    if mask_path:
        if os.path.exists(mask_path):
            os.remove(mask_path)
        ds = gdal.GetDriverByName("GTiff").Create(
            mask_path,
            int(local.shape[1]),
            int(local.shape[0]),
            1,
            gdal.GDT_Byte,
            options=["COMPRESS=DEFLATE", "TILED=YES", "PREDICTOR=1"],
        )
    else:
        ds = gdal.GetDriverByName("MEM").Create(
            "", int(local.shape[1]), int(local.shape[0]), 1, gdal.GDT_Byte
        )
    ds.SetGeoTransform(local_gt)
    ds.SetProjection(projection)
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(0)
    band.WriteArray(local.astype(np.uint8) * 255)
    band.SetDescription("Upstream watershed mask; 255 = inside, 0 = outside")
    ds.FlushCache()

    mem = ogr.GetDriverByName("Memory").CreateDataSource("polygonize_mem")
    srs = osr.SpatialReference()
    srs.ImportFromWkt(projection)
    layer = mem.CreateLayer("poly", srs, ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("dn", ogr.OFTInteger))
    gdal.Polygonize(band, band, layer, 0, [], None)
    layer.ResetReading()
    parts = []
    for feat in layer:
        g = feat.GetGeometryRef()
        if g is not None and not g.IsEmpty():
            parts.append(g.Clone())
    if not parts:
        raise RuntimeError("polygonization produced no polygon")
    geom = parts[0]
    for g in parts[1:]:
        geom = geom.Union(g)
    if geom.GetGeometryType() == ogr.wkbPolygon:
        multi = ogr.Geometry(ogr.wkbMultiPolygon)
        multi.AddGeometry(geom)
        geom = multi
    if not geom.IsValid():
        raise ValueError("computed watershed polygon is not topologically valid")
    return geom, {
        "polygon_parts": len(parts),
        "area_m2": float(geom.GetArea()),
        "bbox_abs_0based": [row_min, row_max, col_min, col_max],
    }


def compare_geometries(our_geom: ogr.Geometry, ref_geom: ogr.Geometry) -> dict:
    """Area/overlap/IoU metrics in the shared CRS (must be a projected CRS)."""
    inter = our_geom.Intersection(ref_geom)
    union = our_geom.Union(ref_geom)
    ours_only = our_geom.Difference(ref_geom)
    ref_only = ref_geom.Difference(our_geom)
    our_area = float(our_geom.GetArea())
    ref_area = float(ref_geom.GetArea())
    inter_area = float(inter.GetArea())
    union_area = float(union.GetArea())
    out = {
        "our_area_km2": our_area / 1e6,
        "ref_area_km2": ref_area / 1e6,
        "intersection_km2": inter_area / 1e6,
        "union_km2": union_area / 1e6,
        "our_only_km2": float(ours_only.GetArea()) / 1e6,
        "ref_only_km2": float(ref_only.GetArea()) / 1e6,
        "symdiff_km2": float(ours_only.GetArea() + ref_only.GetArea()) / 1e6,
        "iou_pct": (inter_area / union_area * 100.0) if union_area else float("nan"),
        "ref_covered_by_ours_pct": (inter_area / ref_area * 100.0) if ref_area else float("nan"),
        "ours_inside_ref_pct": (inter_area / our_area * 100.0) if our_area else float("nan"),
        "hausdorff_boundary_m": None,
    }
    out["area_diff_km2"] = out["our_area_km2"] - out["ref_area_km2"]
    out["area_rel_diff_pct"] = (
        out["area_diff_km2"] / out["ref_area_km2"] * 100.0 if ref_area else float("nan")
    )
    try:  # optional extra; OGR metrics above already work without shapely
        import shapely

        a = shapely.from_wkb(bytes(our_geom.ExportToWkb()))
        b = shapely.from_wkb(bytes(ref_geom.ExportToWkb()))
        if not a.is_valid:
            a = shapely.make_valid(a)
        if not b.is_valid:
            b = shapely.make_valid(b)
        out["hausdorff_boundary_m"] = float(
            shapely.hausdorff_distance(a.boundary, b.boundary)
        )
    except Exception:
        pass
    return out
