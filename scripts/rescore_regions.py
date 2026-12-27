#!/usr/bin/env python3
"""Re-score served sites from their stored parameters after a scoring change.

    python3 scripts/rescore_regions.py             # every region + the flagship
    python3 scripts/rescore_regions.py --only eden # one region
    python3 scripts/rescore_regions.py --check     # report, write nothing

Nothing is re-measured. Each file already holds the parameters its scores came
from, so this re-applies the parcel-owner classifier (looking owners up again
only for sites marked public), the shipped scoring and the seeded Dirichlet
draws. Coordinates, river names and drawn streams stay as they are, and a file
whose sites come out the same is not rewritten.
"""
import argparse
import contextlib
import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import real_sources as rs                                  # noqa: E402
from core.scoring import (ALL_PARAMS, SUB_SCORE_WEIGHTS,             # noqa: E402
                          sensitivity_analysis, varying_params)

SEED = 42
FLAGSHIP_DRAWS = 500       # same draws as scripts/robustness_report.py
REGION_DRAWS = 200         # scripts/regions.json defaults.sensitivity_n
SCORED = [*SUB_SCORE_WEIGHTS, "composite_score", "robustness_pct"]


def recheck_owners(doc):
    """Sites marked public on a false name match (SUSAN for USA) become unknown
    (0.5). A lookup that returns nothing, or a different owner than the one that
    matched, leaves the site alone.
    Returns how many changed."""
    prov = doc["provenance"]["parameters"].get("land_ownership") or {}
    owner_at = (rs.parcel_owner_at if "Durham County" in str(prov.get("source"))
                else rs.nc_parcel_owner_at)
    public = [f for f in doc["features"]
              if f["properties"].get("land_ownership") == 1.0]

    def lookup(f):
        p, (lon, lat) = f["properties"], f["geometry"]["coordinates"]
        if p.get("dem_lat") is not None:       # the scored point, not the display snap
            lon, lat = p["dem_lon"], p["dem_lat"]
        return owner_at(lat, lon)

    with ThreadPoolExecutor(3) as pool:
        owners = list(pool.map(lookup, public))
    changed = 0
    for f, owner in zip(public, owners):
        value = rs.land_ownership_from_owner(owner)
        if rs.names_public_hint(owner) and value != 1.0:
            f["properties"]["land_ownership"] = value
            changed += 1
    return changed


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
    args = ap.parse_args()

    import run_regions as rr
    paths = [p for p in sorted(rr.OUT_DIR.glob("*.geojson"))
             if not args.only or p.stem in args.only]
    if not args.only:
        paths.append(ROOT / "mock_data" / "candidates.geojson")
    files = owners = 0
    for path in paths:
        raw = path.read_text()
        doc = json.loads(raw)
        if not doc["features"]:
            continue
        flagship = path.parent.name != "regions"
        demoted = recheck_owners(doc)
        moved = rescore(doc, FLAGSHIP_DRAWS if flagship else REGION_DRAWS)
        if moved or demoted:
            files, owners = files + 1, owners + demoted
            print(f"{path.stem:28s} owners corrected: {demoted}", flush=True)
        if args.check:
            continue
        if path.read_text() != raw:            # a region run finished meanwhile
            print(f"{path.stem:28s} changed on disk; skipped, run again", flush=True)
            continue
        if moved or demoted:
            rr.write_region_file(path, rr._json_safe(doc))
        if not flagship:
            sync_index(rr, path.stem, doc)     # also repairs an interrupted run
    print(f"{files} file(s) re-scored, {owners} owner(s) corrected")


if __name__ == "__main__":
    main()
