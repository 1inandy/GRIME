"""
GRIME Core Pipeline
DEM → fill → flow direction → accumulation → stream network → candidate sites

This is the foundation. Get this working FIRST before anything else.
"""

import hashlib
import json
import os
import argparse
import math
from contextlib import contextmanager
import numpy as np
import geopandas as gpd
from shapely.geometry import LineString, Point, shape
from pathlib import Path

from core import ELLERBE_BBOX, UTM_CRS, WGS84


USGS_3DEP_IMAGE_EXPORT = (
    "https://elevation.nationalmap.gov/arcgis/rest/services/"
    "3DEPElevation/ImageServer/exportImage"
)


def _image_server_export_params(bbox, resolution, utm_crs):
    """Build an exact 1/3-arc-second 3DEP export request in target UTM.

    The ImageServer is the same official USGS 3DEP dynamic service as the WMS,
    but avoids py3dep's separate GetCapabilities precheck.  Explicitly filter
    the mosaic to the 1/3-arc-second product so an unfiltered dynamic mosaic
    cannot silently select a legacy higher/lower-resolution layer.
    """
    from pyproj import CRS, Transformer

    west, south, east, north = map(float, bbox)
    transformer = Transformer.from_crs(WGS84, utm_crs, always_xy=True)
    corners = [
        transformer.transform(west, south),
        transformer.transform(west, north),
        transformer.transform(east, south),
        transformer.transform(east, north),
    ]
    xs, ys = zip(*corners)
    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    width = max(1, math.ceil((maxx - minx) / float(resolution)))
    height = max(1, math.ceil((maxy - miny) / float(resolution)))
    if width > 8000 or height > 8000:
        raise ValueError(f"3DEP ImageServer request exceeds 8000 px: {width}x{height}")
    epsg = CRS.from_user_input(utm_crs).to_epsg()
    if epsg is None:
        raise ValueError(f"3DEP ImageServer fallback requires an EPSG CRS, got {utm_crs}")
    return {
        "bbox": f"{minx:.3f},{miny:.3f},{maxx:.3f},{maxy:.3f}",
        "bboxSR": str(epsg),
        "imageSR": str(epsg),
        "size": f"{width},{height}",
        "format": "tiff",
        "pixelType": "F32",
        "interpolation": "RSP_BilinearInterpolation",
        "noData": "-9999",
        "noDataInterpretation": "esriNoDataMatchAny",
        "renderingRule": json.dumps({"rasterFunction": "None"}, separators=(",", ":")),
        "mosaicRule": json.dumps({
            "mosaicMethod": "esriMosaicAttribute",
            "where": "title LIKE 'USGS 1/3 Arc Second%'",
            "sortField": "Best",
            "sortValue": "0",
            "ascending": True,
            "mosaicOperation": "MT_FIRST",
        }, separators=(",", ":")),
        "returnSquarePixels": "false",
        "f": "image",
    }


# Cached 3DEP answers are complete (sea cells carry a value) and reprojection
# leaves at least 0.936 of the grid filled for every box in scripts/regions.json.
MIN_DEM_COVERAGE = 0.9


class UnusableDEM(RuntimeError):
    """The DEM answered is blank, flat, or incomplete."""


def dem_coverage(values, nodata=None):
    """Fraction of cells that hold an elevation. Raises UnusableDEM when the grid
    cannot support stream extraction, so it is never read as "no streams here"."""
    z = np.asarray(values, dtype=float)
    valid = np.isfinite(z) & (np.abs(z) < 9000.0)    # metres; drops fill values
    if nodata is not None:
        valid &= z != nodata
    coverage = float(valid.mean()) if z.size else 0.0
    if coverage < MIN_DEM_COVERAGE:
        raise UnusableDEM(f"DEM covers only {coverage:.0%} of the region box")
    if np.ptp(z[valid]) < 0.1:
        raise UnusableDEM("DEM is one constant elevation")
    return coverage


@contextmanager
def _hyriver_cache_bypassed(bypass):
    """HyRiver reads this switch per request; its cache would repeat a blank answer."""
    old = os.environ.get("HYRIVER_CACHE_DISABLE")
    if bypass:
        os.environ["HYRIVER_CACHE_DISABLE"] = "true"
    try:
        yield
    finally:
        if bypass:
            if old is None:
                os.environ.pop("HYRIVER_CACHE_DISABLE", None)
            else:
                os.environ["HYRIVER_CACHE_DISABLE"] = old


def _readable_tiff(payload):
    """True when every pixel decodes (a truncated download still has a TIFF header)
    and the raster holds a usable DEM (a blank export is a valid TIFF)."""
    from rasterio.errors import RasterioError
    from rasterio.io import MemoryFile

    if len(payload) < 1024 or payload[:4] not in (b"II*\x00", b"MM\x00*"):
        return False
    try:
        with MemoryFile(payload) as memfile, memfile.open() as dataset:
            dem_coverage(dataset.read(1), dataset.nodata)
        return True
    except (RasterioError, UnusableDEM):
        return False


def fetch_dem_image_server(bbox, resolution=10, retries=3, backoff=5.0,
                           utm_crs=UTM_CRS):
    """Fetch a cached official 3DEP 1/3-arc-second GeoTIFF export."""
    import time
    import requests
    import rioxarray
    from rasterio.io import MemoryFile

    params = _image_server_export_params(bbox, resolution, utm_crs)
    cache_dir = Path(__file__).resolve().parents[1] / "cache" / "3dep" / "image-server"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:24]
    cache_path = cache_dir / f"{key}.tif"

    payload = cache_path.read_bytes() if cache_path.exists() else None
    if payload is not None and not _readable_tiff(payload):
        print(f"  [cache] discarding unusable DEM export {cache_path.name}")
        payload = None
    last_err = None
    for attempt in range(1, retries + 1):
        if payload is not None:
            break
        try:
            response = requests.get(
                USGS_3DEP_IMAGE_EXPORT, params=params, timeout=(15, 180)
            )
            response.raise_for_status()
            payload = response.content
            if not _readable_tiff(payload):
                raise RuntimeError(
                    f"3DEP ImageServer returned no usable DEM ({len(payload)} bytes)"
                )
            tmp_path = cache_path.with_name(f"{cache_path.name}.{os.getpid()}.tmp")
            tmp_path.write_bytes(payload)
            os.replace(tmp_path, cache_path)
        except Exception as exc:
            payload = None
            last_err = exc
            print(f"  [retry] 3DEP ImageServer attempt {attempt}/{retries} failed: {exc}")
            if attempt < retries:
                time.sleep(backoff * attempt)
    if payload is None:
        raise RuntimeError(
            f"3DEP ImageServer export failed after {retries} attempts"
        ) from last_err

    with MemoryFile(payload) as memfile, memfile.open() as dataset:
        dem = rioxarray.open_rasterio(dataset, masked=False).squeeze("band", drop=True).load()
    dem.name = "DEM"
    print(f"  3DEP fallback: official filtered ImageServer export ({cache_path.name})")
    return dem


def fetch_dem(bbox, resolution=10, retries=4, backoff=5.0, utm_crs=UTM_CRS):
    """
    Fetch DEM from USGS 3DEP via py3dep, then **reproject to UTM** (C1).

    The DEM is requested in WGS84, but pysheds D8/accumulation, catchment area, and
    channel slope are all metre-based. On a degree grid `pixel_size = transform[0]`
    is ~0.00009°, so catchment area collapsed to the 0.01 km² clamp and the 100 m
    slope reach walked ~1.1M cells off the bottom of the DEM. Reprojecting to UTM
    (metre, near-square cells) before any hydrology fixes both C1a and C1b.
    """
    import time
    import py3dep

    print(f"Fetching DEM for bbox={bbox} at {resolution}m resolution...")
    # USGS 3DEP's WMS (elevation.nationalmap.gov) intermittently 502s on the
    # GetCapabilities precheck py3dep runs; retry with backoff so a transient
    # gateway error doesn't kill the whole live run.
    last_err = None
    dem = None
    for attempt in range(1, retries + 1):
        try:
            with _hyriver_cache_bypassed(isinstance(last_err, UnusableDEM)):
                answer = py3dep.get_map("DEM", bbox, resolution=resolution, crs=WGS84)
            dem_coverage(answer.values, answer.rio.nodata)
            dem = answer
            break
        except Exception as e:
            last_err = e
            print(f"  [retry] 3DEP DEM fetch attempt {attempt}/{retries} failed: {e}")
            if attempt < retries:
                time.sleep(backoff * attempt)
    if dem is None:
        print("  3DEP WMS unavailable; trying official filtered ImageServer export...")
        try:
            dem = fetch_dem_image_server(
                bbox, resolution=resolution, utm_crs=utm_crs
            )
        except Exception as image_err:
            raise RuntimeError(
                f"3DEP DEM fetch failed after {retries} WMS attempts and "
                "the official ImageServer fallback"
            ) from image_err
    # Reproject to UTM so downstream pixel maths are in metres. The zone must match
    # the region (zone-17 metres are badly distorted on the west coast), so callers
    # outside the Durham default pass their own utm_crs.
    dem = dem.rio.reproject(utm_crs)
    px = abs(dem.rio.transform()[0])
    print(f"  DEM shape: {dem.shape}, range: [{float(dem.min()):.1f}, {float(dem.max()):.1f}]m, "
          f"pixel≈{px:.1f} m ({utm_crs})")
    return dem


def process_hydrology(dem_raster, bbox):
    """
    Run pysheds hydrological processing (pysheds ≥0.3/0.5 API):
    fill_pits → fill_depressions → resolve_flats → flowdir → accumulation

    Returns (grid, fdir, acc, elevation_array, transform).

    NOTE: pysheds dropped the old ``Grid().add_gridded_data(...)`` /
    string-named-dataset API (it errored under the pinned pysheds≥0.4). The
    modern API reads rasters via ``Grid.from_raster`` and threads ``Raster``
    objects through each step. The DEM is already reprojected to UTM
    (``fetch_dem``), so we write it to a temporary GeoTIFF and let pysheds inherit
    the affine / CRS / nodata from it.
    """
    import os
    import tempfile
    from pysheds.grid import Grid

    print("Running hydrological processing...")

    if dem_raster.rio.nodata is None:
        dem_raster = dem_raster.rio.write_nodata(-9999.0)

    tmp = tempfile.NamedTemporaryFile(suffix=".tif", delete=False)
    tmp.close()
    try:
        dem_raster.rio.to_raster(tmp.name)
        grid = Grid.from_raster(tmp.name)
        dem = grid.read_raster(tmp.name)

        # Condition the DEM
        print("  Filling pits...")
        pit_filled = grid.fill_pits(dem)

        print("  Filling depressions...")
        flooded = grid.fill_depressions(pit_filled)

        print("  Resolving flats...")
        inflated = grid.resolve_flats(flooded)

        print("  Computing flow direction (D8)...")
        fdir = grid.flowdir(inflated)

        print("  Computing flow accumulation...")
        acc = grid.accumulation(fdir)
    finally:
        os.unlink(tmp.name)

    elevation = np.asarray(dem, dtype=float)   # raw elevation, grid-aligned
    transform = grid.affine
    max_acc = float(np.nanmax(np.asarray(acc)))
    print(f"  Max accumulation: {max_acc:.0f} cells")

    return grid, fdir, acc, elevation, transform


def extract_streams(grid, fdir, acc, threshold=500):
    """
    Extract stream network as GeoJSON-like dict from flow accumulation.
    threshold: minimum accumulation cells to be considered a stream.
    """
    print(f"Extracting stream network (threshold={threshold})...")
    # pysheds ≥0.3's extract_river_network takes a BOOLEAN mask of channelized
    # cells as its 2nd arg — not the raw accumulation. The old call passed `acc`
    # (every acc>0 cell read as "channel" → ~2M degenerate per-cell segments) plus
    # a `threshold=` kwarg that silently lands in **kwargs (forwarded to .view) and
    # is ignored. Build the channel mask explicitly: cells draining ≥ threshold.
    mask = acc > threshold
    streams = grid.extract_river_network(fdir, mask)
    n_features = len(streams.get("features", []))
    print(f"  Extracted {n_features} stream segments")
    return streams


def streams_to_geodataframe(streams_geojson, source_crs=WGS84):
    """Convert pysheds stream GeoJSON dict to a GeoDataFrame."""
    features = streams_geojson.get("features", [])
    if not features:
        return gpd.GeoDataFrame()

    geometries = [shape(f["geometry"]) for f in features]
    gdf = gpd.GeoDataFrame({"geometry": geometries}, crs=source_crs)
    return gdf


def generate_candidates(stream_gdf, spacing_m=200, buffer_m=20, utm_crs=UTM_CRS):
    """
    Generate candidate trap sites by sampling points along the stream network.
    spacing_m: distance between candidates along each stream segment.
    buffer_m: snap to nearest stream point.

    Returns GeoDataFrame of candidate points with stream metadata.
    """
    stream_utm = stream_gdf.to_crs(utm_crs) if str(stream_gdf.crs) != utm_crs else stream_gdf

    candidates = []
    for idx, row in stream_utm.iterrows():
        line = row.geometry
        order = int(row.get("stream_order", 2))  # carry order onto candidates (H3)
        if line.length < spacing_m:
            # Short segment — place one candidate at midpoint
            pt = line.interpolate(0.5, normalized=True)
            candidates.append({
                "geometry": pt,
                "segment_id": idx,
                "position_along": 0.5,
                "segment_length_m": line.length,
                "stream_order": order,
            })
        else:
            n_points = max(1, int(line.length / spacing_m))
            for i in range(n_points):
                frac = (i + 0.5) / n_points
                pt = line.interpolate(frac, normalized=True)
                candidates.append({
                    "geometry": pt,
                    "segment_id": idx,
                    "position_along": frac,
                    "segment_length_m": line.length,
                    "stream_order": order,
                })

    cand_gdf = gpd.GeoDataFrame(candidates, crs=utm_crs)
    print(f"Generated {len(cand_gdf)} candidate sites (spacing={spacing_m}m)")
    return cand_gdf


def compute_stream_order(stream_gdf, snap_m=5.0, utm_crs=UTM_CRS):
    """
    Compute a **stream order** = confluence node-degree heuristic (H3).

    This is NOT true Strahler order (which needs directed downstream topology and
    the "two order-i meet → i+1" rule); it is a junction-degree proxy capped at 5,
    so it is named `stream_order` / documented as such rather than "Strahler".
    Endpoints are snapped to a ~`snap_m` metre grid (was 0.1 m, which fragmented
    the graph so most segments fell to order 1).
    """
    import networkx as nx

    stream_utm = stream_gdf.to_crs(utm_crs) if str(stream_gdf.crs) != utm_crs else stream_gdf.copy()

    def snap(pt):
        return (round(pt[0] / snap_m) * snap_m, round(pt[1] / snap_m) * snap_m)

    G = nx.Graph()
    endpoints = {}
    for idx, row in stream_utm.iterrows():
        coords = list(row.geometry.coords)
        start = snap(coords[0])
        end = snap(coords[-1])
        G.add_edge(start, end, segment_id=idx, length=row.geometry.length)
        endpoints[idx] = (start, end)

    # Degree-based heuristic: confluence degree → order, capped at 5.
    orders = {}
    for idx in stream_utm.index:
        start, end = endpoints[idx]
        deg = max(G.degree(start), G.degree(end))
        orders[idx] = 1 if deg <= 1 else min(deg, 5)

    stream_utm["stream_order"] = stream_utm.index.map(orders).fillna(1).astype(int)
    return stream_utm


# Backwards-compat alias (the field/function was renamed from "strahler"; H3).
compute_strahler_order = compute_stream_order


def compute_catchment_area(grid, fdir, acc, candidate_row, candidate_col, pixel_size_m):
    """Compute upstream catchment area in km² for a candidate point."""
    acc_value = acc[candidate_row, candidate_col]
    area_km2 = acc_value * (pixel_size_m ** 2) / 1e6
    return max(area_km2, 0.01)


def snap_to_channel(acc, r, c, radius=2):
    """Snap a candidate pixel to the highest-accumulation cell in a small window.

    Candidates are interpolated along the *vector* stream network; mapping them back
    onto the accumulation raster can land a cell or two off the channel (low acc →
    catchment collapses to the 0.01 km² clamp floor). Snapping to the local
    max-accumulation cell recovers the true channel pour point so the catchment area
    reflects the stream the candidate sits on.
    """
    acc = np.asarray(acc)
    nr, nc = acc.shape
    r0, r1 = max(0, r - radius), min(nr, r + radius + 1)
    c0, c1 = max(0, c - radius), min(nc, c + radius + 1)
    window = acc[r0:r1, c0:c1]
    if window.size == 0 or not np.isfinite(window).any():
        return r, c
    dr, dc = np.unravel_index(np.nanargmax(window), window.shape)
    return r0 + int(dr), c0 + int(dc)


def run_pipeline(bbox=ELLERBE_BBOX, resolution=10, threshold=500,
                 spacing_m=200, output_dir="cache/live_work",
                 hydrology=None, return_hydrology=False, utm_crs=UTM_CRS):
    """
    Full pipeline: DEM → streams → candidates → GeoJSON output.
    This is what you run before the hackathon to validate everything.

    ``hydrology`` lets a caller pass a precomputed
    ``(grid, fdir, acc, elevation, transform)`` tuple so the DEM is not fetched +
    conditioned twice (run_live reuses the one it already built). Set
    ``return_hydrology=True`` to get that tuple back alongside the results.
    """
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    # Steps 1-2: Fetch DEM + hydrological processing (reuse if provided).
    if hydrology is None:
        dem = fetch_dem(bbox, resolution=resolution, utm_crs=utm_crs)
        hydrology = process_hydrology(dem, bbox)
    grid, fdir, acc, elevation, transform = hydrology

    # Step 3: Extract stream network
    streams = extract_streams(grid, fdir, acc, threshold=threshold)
    # (fix-pass-2 Phase 5) The raw stream network is no longer dumped to
    # streams.geojson: it was a write-only intermediate — raw UTM metres,
    # empty properties, no reader anywhere (API, dashboards, scripts) — that
    # accumulated 600 KB per run dir. The drawn rivers come from OSM/NHD.

    # Step 4: Convert to GeoDataFrame and compute stream order (H3 heuristic).
    # The pysheds grid is UTM, so the extracted stream coords are UTM metres.
    stream_gdf = streams_to_geodataframe(streams, source_crs=utm_crs)
    if stream_gdf.empty:
        print("ERROR: No streams extracted. Try lowering the threshold.")
        return (None, None, hydrology) if return_hydrology else (None, None)

    stream_gdf = compute_stream_order(stream_gdf, utm_crs=utm_crs)

    # Step 5: Generate candidate sites (carrying stream_order onto each candidate)
    candidates = generate_candidates(stream_gdf, spacing_m=spacing_m, utm_crs=utm_crs)

    # Add pixel coordinates for DEM lookups. C1: the DEM grid is now UTM (metres),
    # and generate_candidates already works in UTM — so map candidates straight onto
    # the metric affine, no WGS84 round-trip, and pixel_size is metres.
    pixel_size = abs(transform[0])
    for idx, row in candidates.iterrows():
        pt = row.geometry  # UTM
        col = int((pt.x - transform[2]) / transform[0])
        r = int((pt.y - transform[5]) / transform[4])
        r = int(np.clip(r, 0, elevation.shape[0] - 1))
        col = int(np.clip(col, 0, elevation.shape[1] - 1))
        # Snap to the channel (max-accumulation cell nearby) so the catchment area
        # reflects the real stream rather than an off-channel pixel (C1a clamp).
        r, col = snap_to_channel(acc, r, col, radius=2)

        # Lat/lon for API lookups (StreamStats etc.) computed once per candidate.
        pt_wgs = gpd.GeoDataFrame(
            {"geometry": [pt]}, crs=utm_crs
        ).to_crs(WGS84).geometry.iloc[0]

        candidates.at[idx, "pixel_row"] = int(r)
        candidates.at[idx, "pixel_col"] = int(col)
        candidates.at[idx, "elevation_m"] = float(elevation[int(r), int(col)])
        candidates.at[idx, "accumulation"] = float(acc[int(r), int(col)])
        candidates.at[idx, "catchment_area_km2"] = compute_catchment_area(
            grid, fdir, acc, int(r), int(col), pixel_size
        )
        candidates.at[idx, "lat"] = pt_wgs.y
        candidates.at[idx, "lon"] = pt_wgs.x

    # Save candidates
    cand_wgs = candidates.to_crs(WGS84)
    cand_path = output_path / "candidates.geojson"
    cand_wgs.to_file(cand_path, driver="GeoJSON")
    print(f"Saved {len(candidates)} candidates to {cand_path}")

    if return_hydrology:
        return stream_gdf, candidates, hydrology
    return stream_gdf, candidates


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="GRIME DEM Pipeline")
    parser.add_argument("--bbox", type=str, default="-79.05,35.90,-78.75,36.05",
                        help="Bounding box: west,south,east,north")
    parser.add_argument("--resolution", type=int, default=10, help="DEM resolution in meters")
    parser.add_argument("--threshold", type=int, default=500, help="Flow accumulation threshold")
    parser.add_argument("--spacing", type=int, default=200, help="Candidate spacing in meters")
    parser.add_argument("--output", type=str, default="cache/live_work", help="Output directory")

    args = parser.parse_args()
    bbox = tuple(float(x) for x in args.bbox.split(","))

    run_pipeline(
        bbox=bbox,
        resolution=args.resolution,
        threshold=args.threshold,
        spacing_m=args.spacing,
        output_dir=args.output,
    )
