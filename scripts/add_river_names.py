#!/usr/bin/env python3
"""
Bake real river names, drawn waterway geometry, and on-creek display positions
into every scored region file.

Region sites come from the DEM stream network and carry only a numeric segment
id. This script enriches mock_data/regions/<slug>.geojson server-side, from REAL
sources only (no fabricated names or geometry):

  1. NAME  — each site gets `river_name`: its nearest NAMED waterway within 1 km
     (distance-tiered, whole-geometry snap, specific names preferred over bare
     generics, but a real generic name is kept rather than nulled). Sites with
     no named waterway within 1 km stay null; if such a site sits on a real but
     UNNAMED mapped waterway it is flagged `on_unnamed_waterway` so the UI can
     say "Unnamed creek" instead of a bare segment id.
  2. DRAW  — a `streams` FeatureCollection with the FULL mapped waterway
     network:
       - one merged feature per NAMED river's surface reaches. Where OSM only
         partially maps a river, NHD flowlines that are NOT near any OSM
         geometry of that river are merged in as gap-fill — rivers no longer
         cut off where one source stops. (Near-duplicate NHD is dropped, so no
         parallel double lines.)
       - that river's CULVERTED/UNDERGROUND reaches (>=100 m) as a separate
         feature with underground:1 — the explorer draws them dashed, so a
         river that dives under a city stays visually continuous instead of
         leaving floating fragments.
       - every UNNAMED surface waterway (OSM, same per-type length gates as the
         live explorer, plus NHD flowlines with no GNIS name that OSM doesn't
         cover) as unnamed context lines — DEM sites usually sit on exactly
         these, and without them they looked like dots floating on nothing.
     Rivers carrying >=1 site render bright; everything else renders as
     distance-faded context.
  3. SNAP  — each named site's DISPLAY coordinate snaps to the nearest point on
     its river's drawn geometry (surface or dashed-underground) within 150 m.
     Unnamed sites snap to the nearest unnamed waterway within 150 m. The
     original DEM coordinate is preserved in `dem_lat`/`dem_lon` (and the
     untouched `lat`/`lon` properties). NOTHING scientific changes: every
     score, sub-score, rank, and DEM-derived parameter is byte-identical —
     only the displayed geometry moves, and only within 150 m.

Sources (all cached on disk, see core.real_sources):
  - OSM waterway ways (Overpass, kind=waterways): ONE query per region returns
    the named ways (the NAMING pool, minus NOT_A_STREAM structures such as
    dams and pressurised pipes) and every river/stream/canal/
    drain/ditch incl. unnamed (the GEOMETRY pool); they are separated here. The
    region runner's stream mask uses the same query, so baking a freshly scored
    region needs no further Overpass call.
  - USGS NHDPlus flowlines, named + unnamed (WaterData WFS, kind=nhdname).

Honest failure states: if ANY source fails to fetch, the file is left exactly
as it was (names, geometry, snaps, streams). Idempotent: re-runs re-derive the
snap from dem_lat/dem_lon, never from an already-snapped coordinate. Every write
is atomic and refused if anything beyond the display fields would change.

Overpass is called serially, one attempt per region, --pace seconds apart, and
the run stops after 3 failed regions in a row. Rerun with --missing to resume;
regions that failed last time go to the back of the queue.

Run:  python3 scripts/add_river_names.py --missing  # regions without names yet
      python3 scripts/add_river_names.py            # all built regions
      python3 scripts/add_river_names.py --only durham,cary-nc
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import geopandas as gpd
import pyproj
from shapely.geometry import LineString, MultiLineString, Point, mapping
from shapely.geometry import shape as shape_of
from shapely.ops import linemerge, nearest_points, unary_union

from core.real_sources import (_cache_path, cached_get_json,
                               nhd_flowlines_in_bbox, read_cached_json)

REGIONS = Path(_ROOT) / "mock_data/regions"
OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter"]
# Same operator knob as scripts/run_regions.py: try this mirror first.
_ep = os.environ.get("GRIME_OVERPASS_ENDPOINT", "").rstrip("/")
if _ep:
    _ep = _ep.removesuffix("/interpreter") + "/interpreter"
    OVERPASS = [_ep] + [u for u in OVERPASS if u != _ep]
# main() switches to one polite attempt per region; the region runner keeps the
# retries and the second mirror, because it cannot continue without a mask.
SINGLE_ATTEMPT = False
PACE_S = 0.0                # minimum gap between two Overpass calls
MAX_CONSECUTIVE_FAILURES = 3
_last_overpass = None

# Bare type-words: kept when they're the only real label available, but a
# *specific* name (anything not exactly one of these) is preferred nearby.
GENERIC = {"river", "creek", "stream", "canal", "drain", "ditch", "run",
           "branch", "brook", "bayou", "wash", "slough", "gut", "swamp",
           "lake", "pond", "reservoir", "channel"}

# Distance-tiered matching. Take the nearest named waterway within MAX_M; a bare
# generic name must be GENERIC_PENALTY_M closer than a specific one to win.
MAX_M = 1000.0
TIERS = (300.0, 600.0, 1000.0)     # reported confidence bands
GENERIC_PENALTY_M = 250.0
# Buffer the fetch bbox so a river whose named segment sits just past the region
# edge still names sites near that edge (~2 km).
BBOX_BUFFER_DEG = 0.02

# Display snap + drawn-geometry hygiene.
SNAP_M = 150.0        # snap a site onto drawn geometry only within this
MIN_PART_M = 200.0    # drop stray merged fragments shorter than this ...
MIN_TOTAL_M = 1000.0  # ... but only when the river has >= this much total length
SIMPLIFY_M = 5.0      # simplify tolerance for drawn lines (UTM metres)
MIN_UNDER_M = 100.0   # underground reaches shorter than this are road-crossing
                      # stubs — skipped (the "dashed culvert spaghetti" guard)
MIN_CONTEXT_M = 500.0 # site-less NAMED rivers shorter than this are noise
NHD_DUP_M = 100.0     # NHD line ~this close to OSM geometry = same channel; drop.
                      # NHDPlus medium-res (1:100k) sits 50-100 m off the real
                      # centreline — at 40 m its coarse duplicates of OSM creeks
                      # slipped through and drew as misaligned stubs.
MIN_NHD_UNNAMED_M = 300.0   # unnamed NHD shorter than this is braid/wetland noise
# Unnamed OSM ways: same per-type minimum lengths the live explorer uses, so a
# backyard ditch doesn't become map clutter.
MIN_LEN_M = {"river": 50, "canal": 50, "stream": 120, "drain": 250, "ditch": 250}
STREAM_DECIMALS = 5         # drawn-line precision (~1 m, below SIMPLIFY_M)

# Named structures and accesses on or beside a channel: never a site's river name, never drawn.
# Filtered here because the query text is the cache key.
NOT_A_STREAM = {"dam", "weir", "pressurised", "dock", "lock_gate", "link",
                "fish_pass", "boatyard", "fuel", "put_in", "floodgate",
                "flow_control"}

# The only site properties this script may write (plus the display coordinate).
DISPLAY_PROPS = ("river_name", "dem_lat", "dem_lon", "snap_dist_m",
                 "on_unnamed_waterway")


def _is_generic(name):
    return name.strip().lower() in GENERIC


def _underground(tags):
    t = tags or {}
    return (t.get("tunnel") in ("yes", "culvert", "building_passage")
            or t.get("covered") == "yes" or t.get("layer") in ("-1", "-2"))


def _usable(j):
    # Overpass 200-with-remark = truncated/timed out, not a complete answer
    return isinstance(j, dict) and "elements" in j and "remark" not in j


def _cached_elements(query, kind):
    """Elements of an already cached Overpass answer from any mirror, or None."""
    for url in OVERPASS:
        j = read_cached_json(url, {"data": query}, kind)
        if _usable(j):
            return j["elements"]
    return None


def _waterway_elements(bbox):
    """The region's single Overpass query: named waterway ways of ANY type plus
    all five channel types, named or not. Cached (kind=waterways). None on
    fetch failure."""
    global _last_overpass
    w, s, e, n = bbox
    box = f"({s},{w},{n},{e})"
    q = (f'[out:json][timeout:180];'
         f'(way["waterway"]["name"]{box};'
         f'way["waterway"~"^(river|stream|canal|drain|ditch)$"]{box};);out geom;')
    elements = _cached_elements(q, "waterways")
    if elements is not None:
        return elements
    for url in OVERPASS[:1] if SINGLE_ATTEMPT else OVERPASS:
        if _last_overpass is not None:
            time.sleep(max(0.0, _last_overpass + PACE_S - time.monotonic()))
        j = cached_get_json(url, {"data": q}, kind="waterways", timeout=200,
                            retries=1 if SINGLE_ATTEMPT else 4)
        _last_overpass = time.monotonic()
        if _usable(j):
            return j["elements"]
        if not SINGLE_ATTEMPT:
            time.sleep(2)
    return None


def _ways(elements):
    """[(name_or_empty, [(lon,lat),...], meta), ...] for drawable ways."""
    out = []
    for el in elements:
        g = el.get("geometry")
        tags = el.get("tags", {}) or {}
        if not g or len(g) < 2:
            continue
        meta = {"waterway": tags.get("waterway", "stream"),
                "underground": _underground(tags)}
        out.append(((tags.get("name", "") or "").strip(),
                    [(p["lon"], p["lat"]) for p in g], meta))
    return out


def named_waterways(bbox):
    """Named OSM waterway ways within bbox (west,south,east,north), except the
    NOT_A_STREAM structures: the NAMING pool. Returns [(name, [(lon,lat),...], meta), ...] or None on
    fetch failure."""
    w, s, e, n = bbox
    # Answers cached before the two queries were combined stay authoritative.
    elements = _cached_elements(
        f'[out:json][timeout:90];'
        f'(way["waterway"]["name"]({s},{w},{n},{e}););out geom;', "rivername")
    if elements is None:
        elements = _waterway_elements(bbox)
    return None if elements is None else [
        x for x in _ways(elements)
        if x[0] and x[2]["waterway"] not in NOT_A_STREAM]


def all_waterways(bbox):
    """ALL OSM river/stream/canal/drain/ditch ways (named + unnamed) within
    bbox: the GEOMETRY pool. Returns [(name_or_empty, [(lon,lat),...], meta),
    ...] or None on fetch failure."""
    w, s, e, n = bbox
    elements = _cached_elements(
        f'[out:json][timeout:120];'
        f'(way["waterway"~"^(river|stream|canal|drain|ditch)$"]'
        f'({s},{w},{n},{e}););out geom;', "riverall")
    if elements is None:
        elements = _waterway_elements(bbox)
    return None if elements is None else [
        x for x in _ways(elements) if x[2]["waterway"] in MIN_LEN_M]


def named_flowlines_nhd(bbox):
    """ALL NHDPlus flowlines (named and unnamed) within bbox (w,s,e,n). Cached +
    paginated. Returns [(gnis_name_or_empty, geojson_geometry), ...], or None on
    any fetch failure or incomplete result (never a truncated pool)."""
    feats = nhd_flowlines_in_bbox(bbox)
    if feats is None:
        return None
    out = []
    for f in feats:
        nm = ((f.get("properties") or {}).get("gnis_name") or "").strip()
        g = f.get("geometry")
        if g:
            out.append((nm, g))
    return out


def _match(pt, gdf, sindex):
    """Nearest named waterway to a UTM point within MAX_M, preferring specific
    names. Returns (name, distance_m) or (None, None)."""
    try:
        cand = list(sindex.query(pt.buffer(MAX_M)))
    except Exception:
        cand = list(range(len(gdf)))
    best, best_d, best_score = None, None, None
    for j in cand:
        row = gdf.iloc[j]
        d = row.geometry.distance(pt)
        if d > MAX_M:
            continue
        score = d + (GENERIC_PENALTY_M if row["is_generic"] else 0.0)
        if best_score is None or score < best_score:
            best_score, best, best_d = score, row["name"], d
    return best, best_d


def _waterway_order(ww):
    return {"river": 4, "canal": 3}.get(ww, 2)


def _merge_parts(geoms_utm, drop_fragments=True):
    """Union + line-merge geometries into clean LineString parts (UTM),
    optionally dropping short stray fragments (never the whole set)."""
    if not geoms_utm:
        return []
    u = unary_union(geoms_utm)
    m = linemerge(u) if u.geom_type != "LineString" else u
    parts = list(m.geoms) if m.geom_type == "MultiLineString" else [m]
    parts = [p for p in parts if p.geom_type == "LineString" and p.length > 0]
    if drop_fragments:
        total = sum(p.length for p in parts)
        if total >= MIN_TOTAL_M:
            kept = [p for p in parts if p.length >= MIN_PART_M]
            if kept:
                parts = kept
    return [p.simplify(SIMPLIFY_M) for p in parts]


def _far_from(line, obstacles_union, min_d):
    """True when >=70% of sampled points on `line` are at least min_d away from
    obstacles_union — i.e. the line covers a reach the obstacles don't."""
    if obstacles_union is None or obstacles_union.is_empty:
        return True
    n = max(3, min(15, int(line.length // 200) + 3))
    far = 0
    for i in range(n):
        p = line.interpolate(line.length * (i + 0.5) / n)
        if p.distance(obstacles_union) >= min_d:
            far += 1
    return far >= 0.7 * n


def _round_coords(geom_4326, nd=STREAM_DECIMALS):
    gj = mapping(geom_4326)

    def rnd(c):
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            return [round(c[0], nd), round(c[1], nd)]
        return [rnd(x) for x in c]

    gj["coordinates"] = rnd(gj["coordinates"])
    return gj


def _dem_lonlat(feature):
    """A site's scored DEM position, whether or not its display point is snapped."""
    p = feature["properties"]
    if p.get("dem_lat") is not None and p.get("dem_lon") is not None:
        return float(p["dem_lon"]), float(p["dem_lat"])
    c = feature["geometry"]["coordinates"]
    return float(c[0]), float(c[1])


def lacks_river_names(doc):
    """True for a scored region document whose sites or rivers are not baked."""
    feats = doc.get("features") or []
    return bool(feats) and ("streams" not in doc or any(
        "river_name" not in f["properties"] for f in feats))


def regions_missing_names(directory=None):
    """Slugs of the region files that still need this script, sorted. An
    unreadable file is listed too: the bake then reports it by name."""
    def missing(path):
        try:
            return lacks_river_names(json.loads(path.read_text()))
        except ValueError:
            return True
    return [p.stem for p in sorted(Path(directory or REGIONS).glob("*.geojson"))
            if missing(p)]


def carry_river_names(old, new):
    """Copy the baked display fields of `old` onto a re-scored `new` document.
    Only when both hold exactly the same sites in the same region; ranks and
    scores may differ. Returns True when copied, else leaves `new` alone."""
    if lacks_river_names(old) or not new.get("features"):
        return False
    a, b = old.get("region") or {}, new.get("region") or {}
    if any(a.get(k) != b.get(k) for k in ("bbox", "utm_epsg")):
        return False
    baked = {_dem_lonlat(f): f for f in old["features"]}
    sites = [_dem_lonlat(f) for f in new["features"]]
    if not (len(old["features"]) == len(baked) == len(sites)
            and set(sites) == set(baked)):
        return False
    for f, site in zip(new["features"], sites):
        src = baked[site]
        f["geometry"]["coordinates"] = list(src["geometry"]["coordinates"])
        f["properties"].update({k: src["properties"][k] for k in DISPLAY_PROPS
                                if k in src["properties"]})
    new["streams"] = old["streams"]
    return True


def write_region_file(path, doc):
    """Atomically write a region document: indent=1 as always, except that each
    drawn stream takes one compact line."""
    body = {k: v for k, v in doc.items() if k != "streams"}
    mark = "@@streams@@"
    if "streams" in doc:
        body["streams"] = mark
    text = json.dumps(body, indent=1, sort_keys=True, allow_nan=False) + "\n"
    if "streams" in doc:
        lines = ",\n".join(
            json.dumps(f, sort_keys=True, allow_nan=False, separators=(",", ":"))
            for f in doc["streams"]["features"])
        head, tail = text.rsplit(f'"{mark}"', 1)
        text = (head + '{"type": "FeatureCollection", "features": ['
                + (f"\n{lines}\n " if lines else "") + "]}" + tail)
    path = Path(path)
    tmp = path.with_name(f"{path.name}.tmp{os.getpid()}")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _scored_content(doc):
    """Everything this script must not change, in file order, as one string."""
    out = {k: v for k, v in doc.items() if k not in ("streams", "features")}
    out["features"] = [
        {**f, "geometry": {"type": f["geometry"]["type"], "dem": _dem_lonlat(f)},
         "properties": {k: v for k, v in f["properties"].items()
                        if k not in DISPLAY_PROPS}}
        for f in doc.get("features", [])]
    return json.dumps(out, sort_keys=True)


def _save_baked(path, doc, scored_before):
    """Write only if scores, ranks, parameters, provenance, feature order and
    DEM positions are untouched and every display point is within SNAP_M."""
    if _scored_content(doc) != scored_before:
        raise AssertionError("bake would change scored content")
    geod = pyproj.Geod(ellps="WGS84")
    for f in doc["features"]:
        moved = geod.inv(*_dem_lonlat(f), *f["geometry"]["coordinates"])[2]
        if moved > SNAP_M + 1.0:      # +1 m: UTM scale and coordinate rounding
            raise AssertionError(f"display point moved {moved:.0f} m")
    # The fetches take minutes: never put old scores back over a newer re-score.
    if _scored_content(json.loads(path.read_text())) != scored_before:
        raise RuntimeError("region was re-scored during the bake; run it again")
    write_region_file(path, doc)


def _failed_before():
    try:
        return set(json.loads(_cache_path("bake", "failed").read_text()))
    except (OSError, ValueError, TypeError):
        return set()


def add_names(slug):
    path = REGIONS / f"{slug}.geojson"
    doc = json.loads(path.read_text())
    feats = doc.get("features", [])
    if not feats:
        return slug, 0, 0, "zero-site region", {}
    region = doc.get("region", {})
    bbox = region.get("bbox")
    utm = f"EPSG:{region.get('utm_epsg', 32617)}"
    if not bbox:
        return slug, 0, 0, "no bbox in region block", {}

    fb = (bbox[0] - BBOX_BUFFER_DEG, bbox[1] - BBOX_BUFFER_DEG,
          bbox[2] + BBOX_BUFFER_DEG, bbox[3] + BBOX_BUFFER_DEG)
    scored_before = _scored_content(doc)
    # NHD first, and stop at the first failure: no Overpass call is spent on a
    # region that cannot be completed anyway.
    nhd = named_flowlines_nhd(fb)
    named = named_waterways(fb) if nhd is not None else None
    allw = all_waterways(fb) if named is not None else None
    if named is None or allw is None or nhd is None:
        # ANY source down → touch nothing. Names, snapped geometry and drawn
        # rivers are derived together; a partial rebuild would strand them.
        kept = sum(1 for f in feats if f["properties"].get("river_name"))
        which = ("nhd" if nhd is None else
                 "overpass-names" if named is None else "overpass-all")
        return slug, len(feats), kept, f"{which} fetch failed (kept existing)", {}

    to_utm = pyproj.Transformer.from_crs("EPSG:4326", utm, always_xy=True).transform
    tf_back = pyproj.Transformer.from_crs(utm, "EPSG:4326", always_xy=True)

    # ── NAMING pool (stable rivername cache + named NHD) ──
    pool_names, pool_geoms, pool_gen = [], [], []
    for nm, coords, meta in named:
        try:
            g = LineString(coords)
        except Exception:
            continue
        pool_names.append(nm); pool_geoms.append(g); pool_gen.append(_is_generic(nm))
    for nm, gj in nhd:
        if not nm:
            continue
        try:
            g = shape_of(gj)
        except Exception:
            continue
        pool_names.append(nm); pool_geoms.append(g); pool_gen.append(_is_generic(nm))

    if not pool_geoms and not allw and not nhd:
        # Both sources succeeded but mapped nothing nearby. Null the names and
        # undo previous snapping so nothing points at missing rivers. (Unnamed
        # waterways alone continue below: they are drawn and snapped to.)
        for f in feats:
            p = f["properties"]
            p["river_name"] = None
            if p.get("dem_lat") is not None and p.get("dem_lon") is not None:
                f["geometry"]["coordinates"] = [p["dem_lon"], p["dem_lat"]]
            for k in ("dem_lat", "dem_lon", "snap_dist_m", "on_unnamed_waterway"):
                p.pop(k, None)
        doc["streams"] = {"type": "FeatureCollection", "features": []}
        _save_baked(path, doc, scored_before)
        return slug, len(feats), 0, "no named waterways in bbox", {}

    match_gdf = gpd.GeoDataFrame(
        {"name": pool_names, "is_generic": pool_gen},
        geometry=pool_geoms, crs="EPSG:4326").to_crs(utm)
    sindex = match_gdf.sindex

    # ── Site source coordinates: ALWAYS the DEM position (idempotency) ──
    src_lonlat = [_dem_lonlat(f) for f in feats]
    sites_utm = gpd.GeoSeries([Point(lon, lat) for lon, lat in src_lonlat],
                              crs="EPSG:4326").to_crs(utm)

    # ── 1. NAME each site ──
    n_named = 0
    stats = {"osm": 0, "nhd": 0, "generic": 0, "t300": 0, "t600": 0, "t1000": 0,
             "snapped": 0, "rivers": 0, "context": 0, "unnamed_ways": 0,
             "snap_unnamed": 0}
    site_river = [None] * len(feats)
    for i, pt in enumerate(sites_utm):
        name, dist = _match(pt, match_gdf, sindex)
        if name:
            feats[i]["properties"]["river_name"] = name
            site_river[i] = name.strip().lower()
            n_named += 1
            if _is_generic(name):
                stats["generic"] += 1
            stats["t300" if dist <= TIERS[0] else
                  "t600" if dist <= TIERS[1] else "t1000"] += 1
        else:
            feats[i]["properties"]["river_name"] = None   # honest null

    # ── 2. DRAW the full network ──
    # Group OSM geometry by river name; collect the unnamed pool. NAMED rivers
    # take geometry from BOTH queries: the riverall pool (5 channel types, any
    # name) AND the rivername pool (named, minus NOT_A_STREAM) — the naming pool
    # includes named types (fairways, tidal channels) that the 5-type query
    # misses; a site named after one must still get a drawn line.
    # unary_union dedupes ways present in both.
    rivers = {}   # key → {display, surf:[], under:[], ww:{}}
    unnamed_osm = []      # (geom4326, ww) — surface ways
    unnamed_bridges = []  # short unnamed culverts: bridge the network, never dashed
    for nm, coords, meta in list(allw) + [w for w in named if w[0]]:
        try:
            g = LineString(coords)
        except Exception:
            continue
        if nm:
            k = nm.strip().lower()
            r = rivers.setdefault(k, {"display": nm, "surf": [], "under": [],
                                      "ww": {}})
            (r["under"] if meta["underground"] else r["surf"]).append(g)
            r["ww"][meta["waterway"]] = r["ww"].get(meta["waterway"], 0) + g.length
        else:
            if meta["underground"]:
                unnamed_bridges.append(g)   # length-gated to <MIN_UNDER_M below
                continue
            unnamed_osm.append((g, meta["waterway"]))
    nhd_by_name, nhd_unnamed = {}, []
    for nm, gj in nhd:
        try:
            g = shape_of(gj)
        except Exception:
            continue
        if nm:
            nhd_by_name.setdefault(nm.strip().lower(), []).append(g)
        else:
            nhd_unnamed.append(g)

    site_keys = {}
    for k in site_river:
        if k:
            site_keys[k] = site_keys.get(k, 0) + 1

    def utm_series(geoms):
        return list(gpd.GeoSeries(geoms, crs="EPSG:4326").to_crs(utm)) if geoms else []

    # All OSM geometry (any name, incl. underground) in UTM — the obstacle set
    # NHD must stay clear of to count as gap-fill rather than a duplicate.
    _all_osm = []
    for _nm, c, _m in allw:
        try:
            _all_osm.append(LineString(c))
        except Exception:
            continue
    all_osm_utm = utm_series(_all_osm)
    all_osm_union = unary_union(all_osm_utm) if all_osm_utm else None

    stream_feats = []
    snap_targets = {}       # riverKey → [parts] (surface + underground, UTM)
    for key in sorted(set(rivers) | set(nhd_by_name)):
        r = rivers.get(key, {"display": None, "surf": [], "under": [], "ww": {}})
        n_sites = site_keys.get(key, 0)
        surf_utm = utm_series(r["surf"])
        under_utm = utm_series(r["under"])
        river_osm_union = unary_union(surf_utm + under_utm) if (surf_utm or under_utm) else None
        # NHD gap-fill: keep only flowlines of this river that OSM doesn't cover.
        fill = [g for g in utm_series(nhd_by_name.get(key, []))
                if _far_from(g, river_osm_union, NHD_DUP_M)]
        display = r["display"] or next(
            (nm for nm, gj in nhd if nm and nm.strip().lower() == key), key)
        # Short culverted ways (< MIN_UNDER_M — road crossings, driveways) BRIDGE
        # the surface line instead of leaving a break at every street; only
        # substantial underground reaches draw dashed.
        bridges = [g for g in under_utm if g.length < MIN_UNDER_M]
        long_under = [g for g in under_utm if g.length >= MIN_UNDER_M]
        surf_parts = _merge_parts(surf_utm + bridges) + _merge_parts(fill)
        under_parts = _merge_parts(long_under, drop_fragments=False)
        total_m = sum(p.length for p in surf_parts) + sum(p.length for p in under_parts)
        if not surf_parts and not under_parts:
            continue
        if n_sites == 0 and total_m < MIN_CONTEXT_M:
            continue   # tiny site-less named fragment → noise
        ww = max(r["ww"], key=r["ww"].get) if r["ww"] else (
            "river" if key.endswith("river") else "stream")
        if n_sites > 0:
            snap_targets[key] = surf_parts + under_parts
        for parts, under in ((surf_parts, 0), (under_parts, 1)):
            if not parts:
                continue
            back = list(gpd.GeoSeries(parts, crs=utm).to_crs("EPSG:4326"))
            geom = back[0] if len(back) == 1 else MultiLineString(back)
            stream_feats.append({
                "type": "Feature",
                "geometry": _round_coords(geom),
                "properties": {"name": display, "riverKey": key,
                               "waterway": ww, "order": _waterway_order(ww),
                               "underground": under, "n_sites": n_sites,
                               "length_km": round(sum(p.length for p in parts) / 1000.0, 2)},
            })
        stats["rivers" if n_sites else "context"] += 1

    # Unnamed pool: OSM unnamed surface ways (per-type length gates) + NHD
    # unnamed flowlines clear of ALL OSM geometry. These draw as unnamed context
    # and are the snap targets for unnamed (Segment N) sites.
    pool = []
    for g, ww in zip(utm_series([g for g, _ in unnamed_osm]),
                     [ww for _, ww in unnamed_osm]):
        if g.length >= MIN_LEN_M.get(ww, 120):
            pool.append(g)
    # short unnamed culverts weld the unnamed network across road crossings
    pool += [g for g in utm_series(unnamed_bridges) if g.length < MIN_UNDER_M]
    for g in utm_series(nhd_unnamed):
        if g.length >= MIN_NHD_UNNAMED_M and _far_from(g, all_osm_union, NHD_DUP_M):
            pool.append(g)
    # Merge the whole unnamed pool into CONNECTED lines: consecutive OSM ways of
    # the same ditch become one line (no dangling endpoints), then re-drop
    # anything still under 120 m.
    unnamed_parts = []      # (LineString UTM, ww)
    if pool:
        merged = _merge_parts(pool, drop_fragments=False)
        unnamed_parts = [(p.simplify(SIMPLIFY_M * 2), "stream")
                         for p in merged if p.length >= 120]
    if unnamed_parts:
        back = list(gpd.GeoSeries([g for g, _ in unnamed_parts],
                                  crs=utm).to_crs("EPSG:4326"))
        for (g_utm, ww), g4326 in zip(unnamed_parts, back):
            stream_feats.append({
                "type": "Feature",
                "geometry": _round_coords(g4326),
                "properties": {"name": None, "riverKey": None,
                               "waterway": ww, "order": _waterway_order(ww),
                               "underground": 0, "n_sites": 0,
                               "length_km": round(g_utm.length / 1000.0, 2)},
            })
    stats["unnamed_ways"] = len(unnamed_parts)
    doc["streams"] = {"type": "FeatureCollection", "features": stream_feats}

    unnamed_union = unary_union([g for g, _ in unnamed_parts]) if unnamed_parts else None

    # ── 3. SNAP sites onto drawn geometry (≤ SNAP_M) ──
    for i, f in enumerate(feats):
        p = f["properties"]
        lon0, lat0 = src_lonlat[i]
        pt = sites_utm.iloc[i]
        snapped = False
        target, mark_unnamed = None, False
        key = site_river[i]
        if key and key in snap_targets:
            target = unary_union(snap_targets[key]) if len(snap_targets[key]) > 1 \
                else snap_targets[key][0]
        elif key is None and unnamed_union is not None:
            target, mark_unnamed = unnamed_union, True
        if target is not None and not target.is_empty:
            d = pt.distance(target)
            if d <= SNAP_M:
                on_line = nearest_points(target, pt)[0]
                slon, slat = tf_back.transform(on_line.x, on_line.y)
                f["geometry"]["coordinates"] = [round(slon, 6), round(slat, 6)]
                p["dem_lat"] = lat0
                p["dem_lon"] = lon0
                p["snap_dist_m"] = round(d, 1)
                if mark_unnamed:
                    p["on_unnamed_waterway"] = True
                    stats["snap_unnamed"] += 1
                else:
                    p.pop("on_unnamed_waterway", None)
                stats["snapped"] += 1
                snapped = True
        if not snapped:
            f["geometry"]["coordinates"] = [lon0, lat0]
            for k in ("dem_lat", "dem_lon", "snap_dist_m", "on_unnamed_waterway"):
                p.pop(k, None)

    _save_baked(path, doc, scored_before)
    return slug, len(feats), n_named, "ok", stats


def main(argv=None):
    global SINGLE_ATTEMPT, PACE_S
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=None, help="slug, or comma-separated slugs")
    ap.add_argument("--missing", action="store_true",
                    help="only regions without river names yet (resume)")
    ap.add_argument("--limit", type=int, default=None,
                    help="stop after the first N selected regions")
    ap.add_argument("--pace", type=float, default=7.0,
                    help="min seconds between Overpass calls (cached regions are free)")
    args = ap.parse_args(argv)
    SINGLE_ATTEMPT, PACE_S = True, args.pace
    slugs = sorted(p.stem for p in REGIONS.glob("*.geojson"))
    if args.only:
        wanted = [x.strip() for x in args.only.split(",") if x.strip()]
        unknown = sorted(set(wanted) - set(slugs))
        if unknown:
            ap.error(f"no region file for: {', '.join(unknown)}")
        slugs = wanted
    failed = _failed_before()
    if args.missing:
        missing = set(regions_missing_names())
        # Earlier failures last, or three of them would block every resume.
        slugs = sorted((x for x in slugs if x in missing), key=failed.__contains__)
    if args.limit is not None:
        slugs = slugs[:args.limit]
    failures = in_a_row = 0
    tot_named = tot_sites = 0
    agg = {"snapped": 0, "snap_unnamed": 0, "rivers": 0, "context": 0,
           "unnamed_ways": 0, "t300": 0, "t600": 0, "t1000": 0, "generic": 0}
    for slug in slugs:
        try:
            s, n, n_named, status, st = add_names(slug)
        except Exception as e:
            s, n, n_named, status, st = slug, 0, 0, f"ERROR {type(e).__name__}: {e}", {}
        nullpct = f"{100*(n-n_named)/n:.0f}%" if n else "—"
        extra = ""
        if st:
            extra = (f" [snap {st.get('snapped',0)} ({st.get('snap_unnamed',0)} unnamed) · "
                     f"rivers {st.get('rivers',0)}+{st.get('context',0)}ctx+"
                     f"{st.get('unnamed_ways',0)}unnamed]")
            for k in agg:
                agg[k] += st.get(k, 0)
        print(f"  {s:20s} {n_named:>4}/{n:<4} named · null {nullpct:>4} · {status}{extra}", flush=True)
        tot_named += n_named; tot_sites += n
        bad = "failed" in status or status.startswith("ERROR")
        if bad != (slug in failed):
            failed ^= {slug}
            _cache_path("bake", "failed").write_text(json.dumps(sorted(failed)))
        if bad:
            failures += 1
            in_a_row += 1
            if in_a_row >= MAX_CONSECUTIVE_FAILURES:
                print(f"\n  STOPPED after {in_a_row} failures in a row; those files are "
                      "unchanged. Rerun later with --missing to resume.", flush=True)
                break
        elif n:
            in_a_row = 0
    if tot_sites:
        print(f"\n  TOTAL {tot_named}/{tot_sites} named "
              f"({100*(tot_sites-tot_named)/tot_sites:.1f}% null) · "
              f"snapped {agg['snapped']} (of which {agg['snap_unnamed']} onto unnamed ways) · "
              f"rivers {agg['rivers']} bright + {agg['context']} named-context + "
              f"{agg['unnamed_ways']} unnamed ways", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
