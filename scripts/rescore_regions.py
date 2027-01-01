#!/usr/bin/env python3
"""Bring served sites in line with the current input and scoring rules.

    python3 scripts/rescore_regions.py             # every region + the flagship
    python3 scripts/rescore_regions.py --only eden # one region
    python3 scripts/rescore_regions.py --check     # report, write nothing
    python3 scripts/rescore_regions.py --offline   # use cached answers only

Each file already holds the parameters its scores came from. Four of them are
re-derived, then the shipped scoring and the seeded Dirichlet draws are applied:

  velocity   a region site with no flow data holds null, not the 0.5 m/s default
  EJ index   block groups with no residents take no part
  ownership  parcel owners are classified by the current name rules
  intakes    every NC surface intake within 50 km counts

The EJ index and the intake score are replaced only in a file whose stored values
can be reproduced first, so a change in the source data since the region was
scored never mixes in. A lookup that fails leaves the input alone; the summary
names those files, and running again completes them. Coordinates, river names and
drawn streams stay as they are, and a file that comes out the same is not
rewritten.

Set GRIME_WIRE_CACHE_SEED to a cache folder to copy answers from it instead of
asking again. That folder is never written to.
"""
import argparse
import contextlib
import io
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from shapely.geometry import Point

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import (DURHAM_COUNTY_FIPS, DURHAM_STATE_FIPS, UTM_CRS,    # noqa: E402
                  WGS84, impact)
from core import real_sources as rs                                  # noqa: E402
from core import region_sources as rg                                # noqa: E402
from core.scoring import (ALL_PARAMS, SUB_SCORE_WEIGHTS,             # noqa: E402
                          sensitivity_analysis, varying_params)

SEED = 42
FLAGSHIP_DRAWS = 500       # same draws as scripts/robustness_report.py
REGION_DRAWS = 200         # scripts/regions.json defaults.sensitivity_n
SCORED = [*SUB_SCORE_WEIGHTS, "composite_score", "robustness_pct"]
NC_BBOX = (-84.9, 33.3, -75.0, 37.1)
REQUEST_PAUSE_S = 1.0


def scored_point(f):
    """(lon, lat) the site was scored at, not its display snap."""
    p = f["properties"]
    if p.get("dem_lat") is not None:
        return p["dem_lon"], p["dem_lat"]
    return tuple(f["geometry"]["coordinates"][:2])


def utm_points(doc):
    utm = (doc.get("region") or {}).get("utm_epsg")
    return gpd.GeoSeries([Point(*scored_point(f)) for f in doc["features"]],
                         crs=WGS84).to_crs(f"EPSG:{utm}" if utm else UTM_CRS)


def set_counts(doc, param, n_real):
    """Record how many of a parameter's sites are measured."""
    import run_regions as rr
    prov = doc["provenance"]["parameters"]
    entry = prov.get(param)
    if entry and entry.get("n_sites") and n_real != entry.get("n_real"):
        rr.record_measured_provenance(prov, param, entry.get("source"), n_real,
                                      entry["n_sites"],
                                      rr.MEASURED_FALLBACK_REASONS[param])


def clear_default_velocity(doc):
    """Region files hold 0.5 m/s where a site had no flow data. Make both velocity
    fields null there. Returns how many changed. Not for the flagship, whose
    velocities are all inherited measurements."""
    import run_regions as rr
    changed = 0
    for f in doc["features"]:
        p = f["properties"]
        if p.get("usgs_mean_q_cfs") is None and p.get("flow_velocity_ms") == 0.5:
            p["flow_velocity_ms"] = p["velocity_feasibility"] = None
            changed += 1
    if changed:
        prov = doc["provenance"]["parameters"]
        why = rr.MEASURED_FALLBACK_REASONS
        for name in ("flow_velocity_ms", "velocity_feasibility",
                     "velocity_transport_favorability"):
            entry = prov.get(name)
            if not entry:
                continue
            key = "reason" if entry.get("kind") == "fallback" else "fallback_reason"
            entry[key] = why.get(name, why["flow_velocity_ms"])
            if entry.get("n_sites"):
                entry["n_fallback"] = entry["n_sites"] - int(entry.get("n_real") or 0)
    return changed


def replace_reproduced(doc, param, old, new, tol):
    """Move a parameter from its `old` recomputation to its `new` one. Returns how
    many sites changed, or None when the stored values match neither."""
    def close(a, b):
        return (a is None) == (b is None) and (a is None or abs(a - b) <= tol)

    stored = [f["properties"].get(param) for f in doc["features"]]
    if all(map(close, stored, new)):
        return 0
    if not all(map(close, stored, old)):
        return None
    changed = 0
    for f, was, now in zip(doc["features"], old, new):
        if was != now:             # equal: keep the stored rounding
            f["properties"][param] = now
            changed += 1
    return changed


def blockgroups(doc, flagship, rank_empty):
    if not flagship:
        r = doc["region"]
        return rg.census_blockgroups_for_bbox(tuple(r["bbox"]), f"EPSG:{r['utm_epsg']}",
                                              rank_empty=rank_empty)
    # The flagship ranks within Durham County alone.
    acs = rg._acs_county_rows(DURHAM_STATE_FIPS, DURHAM_COUNTY_FIPS)
    page = rs.cached_get_json(rg._TIGER_URL, {
        "where": f"STATE='{DURHAM_STATE_FIPS}' AND COUNTY='{DURHAM_COUNTY_FIPS}'",
        "outFields": "GEOID", "returnGeometry": "true", "f": "geojson"},
        kind="tigerbg", timeout=90)
    if acs is None or not (page or {}).get("features"):
        return None
    acs["demo_index"] = impact.demographic_index(acs, rank_empty=rank_empty)
    bg = gpd.GeoDataFrame.from_features(page["features"], crs=WGS84).to_crs(UTM_CRS)
    return impact.attach_demographic_index(bg, acs)


def recheck_ej(doc, flagship=False):
    """EJ index without block groups that have no residents. Returns how many sites
    changed, or the reason the file was left alone."""
    import run_regions as rr
    bg = blockgroups(doc, flagship, rank_empty=True)
    if bg is None:
        return "EJ: census data unavailable"
    bg["new_index"] = blockgroups(doc, flagship, rank_empty=False)["demo_index"]

    def index(disc, col):
        if flagship:           # a catchment outside the county takes the county mean
            v = impact._area_weighted_index(
                bg[["geometry"]].assign(demo_index=bg[col]), disc)
        else:
            near = bg.iloc[np.sort(bg.sindex.query(disc))]
            v = rg.area_weighted(near, disc, col)
        return None if v is None or np.isnan(v) else round(v, 4)

    discs = [rr.catchment_disc(pt, f["properties"].get("catchment_area_km2"))
             for f, pt in zip(doc["features"], utm_points(doc))]
    old = [index(d, "demo_index") for d in discs]
    new = [index(d, "new_index") for d in discs]
    unmeasured = [f["properties"].get("ej_index") is None for f in doc["features"]]
    changed = replace_reproduced(doc, "ej_index", old, new, 1.5e-4)
    if changed is None:
        return "EJ: stored values do not match today's census data"
    if changed:
        entry = doc["provenance"]["parameters"]["ej_index"]
        lost = sum(f["properties"]["ej_index"] is None
                   for f in doc["features"]) - sum(unmeasured)
        set_counts(doc, "ej_index", int(entry.get("n_real") or 0) - lost)
        if flagship:
            doc["provenance"]["parameters"]["ej_index"]["source"] = (
                impact.FLAGSHIP_EJ_SOURCE)
    return changed


def recheck_owners(doc):
    """Sites marked public on a name that is not a public body (SUSAN for USA, a
    person named PARK) become unknown (0.5). A lookup that returns nothing, or a
    different owner than the one that matched, leaves the site alone.
    Returns how many changed."""
    public = [f for f in doc["features"]
              if f["properties"].get("land_ownership") == 1.0]
    changed = 0
    for f, owner in zip(public, owners_at(doc, public)):
        value = rs.land_ownership_from_owner(owner)
        if rs.names_public_hint(owner) and value != 1.0:
            f["properties"]["land_ownership"] = value
            changed += 1
    return changed


def on_durham_layer(doc):
    prov = doc["provenance"]["parameters"].get("land_ownership") or {}
    return "Durham County" in str(prov.get("source"))


def owners_at(doc, feats):
    owner_at = rs.parcel_owner_at if on_durham_layer(doc) else rs.nc_parcel_owner_at
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(lambda f: owner_at(*scored_point(f)[::-1]), feats))


def promote_owners(doc):
    """Sites of unknown ownership on land owned by an NC county or a state agency
    become public. Only those name forms are looked for, so other changes in the
    parcel rolls since the region was scored stay out. Returns how many changed, or
    the reason the file was left alone."""
    prov = doc["provenance"]["parameters"].get("land_ownership") or {}
    if "parcels" not in str(prov.get("source")):
        return 0                                       # no parcel layer here
    # Every site, in an order that re-scoring does not change, so running again asks
    # the same question and the cached answer serves.
    sites = sorted(doc["features"], key=scored_point)
    hits = rs.points_on_parcels_like([scored_point(f)[::-1] for f in sites],
                                     ("COUNTY", *rs._NC_AGENCY_HINTS),
                                     durham=on_durham_layer(doc))
    if hits is None:
        return "ownership: no complete answer for counties and state agencies"
    feats = [sites[i] for i in hits
             if sites[i]["properties"].get("land_ownership") == 0.5]
    changed = 0
    for f, owner in zip(feats, owners_at(doc, feats)):
        if rs.land_ownership_from_owner(owner) == 1.0 and (
                rs.is_nc_county(owner)
                or any(h in owner.upper() for h in rs._NC_AGENCY_HINTS)):
            f["properties"]["land_ownership"] = 1.0
            changed += 1
    if changed:                # a public site has an owner, so it is measured
        known = sum(f["properties"].get("land_ownership") == 1.0 for f in doc["features"])
        set_counts(doc, "land_ownership", max(int(prov.get("n_real") or 0), known))
    return changed


def intakes_half_degree(points, bbox):
    """The intakes a query padded by 0.5 degrees on every side returned. The service
    works in NC State Plane, where it takes the rectangle around the box corners."""
    from pyproj import Transformer
    plane = Transformer.from_crs(WGS84, "EPSG:2264", always_xy=True)
    w, s, e, n = bbox[0] - .5, bbox[1] - .5, bbox[2] + .5, bbox[3] + .5
    xs, ys = plane.transform([w, w, e, e], [s, n, s, n])
    px, py = plane.transform([lon for _, lon in points], [lat for lat, _ in points])
    return [p for p, x, y in zip(points, px, py)
            if min(xs) <= x <= max(xs) and min(ys) <= y <= max(ys)]


def recheck_intakes(doc):
    """Intake score over every surface intake within 50 km. Returns how many sites
    changed, or the reason the file was left alone."""
    if (doc["region"].get("state") != "NC" or (doc["provenance"]["parameters"].get(
            "water_intake_score") or {}).get("kind") != "real"):
        return 0
    points = rs.nc_surface_intake_points(NC_BBOX)
    if not points:
        return "intakes: layer unavailable"
    sites = utm_points(doc)

    def scores(pts):
        layer = gpd.GeoDataFrame(geometry=rg.to_utm_points(pts, sites.crs), crs=sites.crs)
        return [round(impact.water_intake_score(pt, layer), 4) for pt in sites]

    changed = replace_reproduced(
        doc, "water_intake_score",
        scores(intakes_half_degree(points, doc["region"]["bbox"])), scores(points), 3e-4)
    return "intakes: stored values do not match the layer" if changed is None else changed


def update_inputs(doc, flagship):
    """Apply the current input rules. Returns (changes per input, problems)."""
    steps = {"ej": recheck_ej(doc, flagship)}
    rs.failed_kinds.clear()
    misses = rs.offline_misses
    steps.update(unknown=recheck_owners(doc), public=promote_owners(doc))
    if not isinstance(steps["public"], str) and (
            rs.failed_kinds or rs.offline_misses > misses):
        steps["owner lookups"] = "ownership: some parcel lookups got no answer"
    if not flagship:
        steps.update(velocity=clear_default_velocity(doc), intakes=recheck_intakes(doc))
    return (Counter({k: v for k, v in steps.items() if not isinstance(v, str)}),
            [v for v in steps.values() if isinstance(v, str)])


def rescore(doc, draws):
    """Scores, ranks, robustness and the varying/constant lists recomputed in
    place. Returns True when any of them moved."""
    feats = doc["features"]
    if not feats:
        return False
    df = pd.DataFrame([{k: f["properties"].get(k)
                        for k in (*ALL_PARAMS, "channel_width_m", "navigable_dist_m")}
                       for f in feats]).apply(pd.to_numeric)
    df["_i"] = range(len(df))
    np.random.seed(SEED)
    with contextlib.redirect_stdout(io.StringIO()):
        scored = sensitivity_analysis(df, n_perturbations=draws)
    if len(scored) != len(feats):
        raise RuntimeError("a served site no longer passes the hard gates")
    before = [{k: f["properties"].get(k) for k in (*SCORED, "rank")} for f in feats]
    out = []
    for rank, (_, row) in enumerate(scored.iterrows(), 1):
        f = feats[int(row["_i"])]
        f["properties"].update({k: round(float(row[k]), 4) for k in SCORED}, rank=rank)
        out.append(f)
    moved = any(old != {k: f["properties"][k] for k in old}
                for old, f in zip(before, feats))
    doc["features"] = out
    varying = sorted(varying_params(df))
    moved = moved or varying != doc["provenance"]["varying"]
    doc["provenance"]["varying"] = varying
    doc["provenance"]["constant"] = sorted(set(ALL_PARAMS) - set(varying))
    return moved


def sync_index(rr, slug, doc):
    """Bring the region's index entry in line with its file, if it is not."""
    entry = next((r for r in rr.load_index()["regions"] if r["slug"] == slug), None)
    if entry is None:
        return
    top = doc["features"][0]["properties"]
    fresh = {**entry, "params_varying": len(doc["provenance"]["varying"]),
             "top_site": {"rank": 1, "segment_id": top.get("segment_id"),
                          "composite": top["composite_score"],
                          "lat": top.get("lat"), "lon": top.get("lon")}}
    if fresh != entry:
        rr.upsert(None, fresh)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", nargs="*", help="region slugs (default: all + flagship)")
    ap.add_argument("--check", action="store_true", help="report without writing")
    ap.add_argument("--offline", action="store_true",
                    help="use cached answers only; inputs without one stay as they are")
    args = ap.parse_args()

    import run_regions as rr
    rs.OFFLINE = args.offline
    rs.PAUSE_S = REQUEST_PAUSE_S
    paths = [p for p in sorted(rr.OUT_DIR.glob("*.geojson"))
             if not args.only or p.stem in args.only]
    if not args.only:
        paths.append(ROOT / "mock_data" / "candidates.geojson")
    files, totals, new_top, overlap, left = 0, Counter(), 0, [], []
    for path in paths:
        raw = path.read_text()
        doc = json.loads(raw)
        if not doc["features"]:
            continue
        flagship = path.parent.name != "regions"
        was = sorted(doc["features"], key=lambda f: f["properties"]["rank"])
        changes, problems = update_inputs(doc, flagship)
        moved = rescore(doc, FLAGSHIP_DRAWS if flagship else REGION_DRAWS)
        for why in problems:
            left.append(f"{path.stem}: {why}")
        dirty = moved or any(changes.values())
        if not args.check and path.read_text() != raw:    # a region run finished meanwhile
            print(f"{path.stem:28s} changed on disk; skipped, run again", flush=True)
            continue
        if dirty:
            files += 1
            totals += changes
            new_top += was[0] is not doc["features"][0]
            ten = {id(f) for f in was[:10]}
            overlap.append(sum(id(f) in ten for f in doc["features"][:10]) / len(ten))
            print(f"{path.stem:28s} " + (", ".join(
                f"{k} {v}" for k, v in sorted(changes.items()) if v) or "scores only"),
                flush=True)
        if args.check:
            continue
        if dirty:
            rr.write_region_file(path, rr._json_safe(doc))
        if not flagship:
            sync_index(rr, path.stem, doc)     # also repairs an interrupted run
    if left:
        print("inputs left as they were:\n  " + "\n  ".join(left))
    print(f"{files} file(s) {'would be ' if args.check else ''}re-scored; sites changed: "
          + (", ".join(f"{k} {v}" for k, v in sorted(totals.items()) if v) or "none"))
    if overlap:
        print(f"different top site in {new_top}; mean top-10 overlap "
              f"{100 * sum(overlap) / len(overlap):.1f}%")


if __name__ == "__main__":
    main()
