#!/usr/bin/env python3
"""
GRIME model drift guard (Phase 5).

`model.json` is the single source of truth for the scoring model. This script
asserts that the Python constants and curve functions match it, failing loudly on
any drift — so docs↔code contradictions (M2/M3) can't silently creep back in.
Run it in CI / the verify step.

Run: python3 scripts/check_model.py   (exit 0 = match, 1 = drift)
"""
import inspect
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd
import geopandas as gpd
import numpy as np
from shapely.geometry import LineString, Point

from core.scoring import SUB_SCORE_WEIGHTS, apply_hard_gates, compute_subscore
from core.generation import GENERATION_WEIGHTS
from core.flow import (
    FLOW_WEIGHTS, estimate_runoff_coefficient, velocity_feasibility,
    velocity_transport_favorability,
)
from core.impact import IMPACT_WEIGHTS as IMPACT_W
from core.feasibility import (
    BANK_XS_BANK_LIMIT_M, BANK_XS_CENTER_SEARCH_M, BANK_XS_HALF_WIDTH_M,
    BANK_XS_NATIVE_SPACING_M, BANK_XS_START_OFFSET_M,
    BANK_XS_TANGENT_REACH_M, BANK_XS_WINDOW_M, FEASIBILITY_WEIGHTS,
    bank_slope_from_profile, bank_slope_score, channel_width_score,
    get_channel_width,
)
from core.pipeline import generate_candidates

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = os.path.join(_ROOT, "model.json")
EXPLORE_HTML = os.path.join(_ROOT, "dashboard", "explore", "index.html")


def approx(a, b, tol=1e-9):
    return abs(a - b) <= tol


def main():
    m = json.load(open(MODEL))
    errors = []

    # 1) parameter weights, per family
    code_fams = {
        "generation": GENERATION_WEIGHTS,
        "flow": FLOW_WEIGHTS,
        "impact": IMPACT_W,
        "feasibility": FEASIBILITY_WEIGHTS,
    }
    n = 0
    for fam, code_w in code_fams.items():
        n += len(code_w)
        model_w = m["parameter_weights"][fam]
        if set(code_w) != set(model_w):
            errors.append(f"{fam}: param names differ {set(code_w) ^ set(model_w)}")
        for k in code_w:
            if k in model_w and not approx(float(code_w[k]), float(model_w[k])):
                errors.append(f"{fam}.{k}: code {code_w[k]} != model {model_w[k]}")

    # 2) parameter count
    if n != m["n_parameters"]:
        errors.append(f"n_parameters: code {n} != model {m['n_parameters']}")
    if n != 27:
        errors.append(f"expected 27 parameters, code has {n}")

    # 3) sub-score weights
    sw = m["subscore_weights"]
    code_sw = {"generation": SUB_SCORE_WEIGHTS["generation_score"],
               "flow": SUB_SCORE_WEIGHTS["flow_score"],
               "impact": SUB_SCORE_WEIGHTS["impact_score"],
               "feasibility": SUB_SCORE_WEIGHTS["feasibility_score"]}
    for k, v in code_sw.items():
        if not approx(v, sw[k]):
            errors.append(f"subscore {k}: code {v} != model {sw[k]}")

    # 4) runoff formula
    rc = m["runoff_coefficient"]
    if not approx(estimate_runoff_coefficient(0.0), rc["intercept"], 1e-6):
        errors.append("runoff intercept mismatch")
    slope_code = (estimate_runoff_coefficient(100.0) - estimate_runoff_coefficient(0.0)) / 100.0
    # (clamped at 0.95, so derive slope on a non-clamped point)
    slope_code = (estimate_runoff_coefficient(10.0) - estimate_runoff_coefficient(0.0)) / 10.0
    if not approx(slope_code, rc["slope"], 1e-6):
        errors.append(f"runoff slope: code {slope_code} != model {rc['slope']}")

    # 5) velocity_feasibility + channel_width_score curves at boundary points
    vf_checks = [(0.0, 0.3), (0.2, 0.7), (1.0, 1.0), (2.0, 0.5), (3.0, 0.1)]
    for v, exp in vf_checks:
        if not approx(velocity_feasibility(v), exp):
            errors.append(f"velocity_feasibility({v})={velocity_feasibility(v)} != {exp}")
    cw_checks = [(0.3, 0.0), (1.0, 0.5), (10.0, 1.0), (25.0, 0.5), (40.0, 0.2), (60.0, 0.0)]
    for w, exp in cw_checks:
        if not approx(channel_width_score(w), exp):
            errors.append(f"channel_width_score({w})={channel_width_score(w)} != {exp}")

    # 5b) frozen bank-slope score curve + the high-resolution input metric.
    bs_checks = [(0.0, 1.0), (14.999, 1.0), (15.0, 0.5),
                 (29.999, 0.5), (30.0, 0.2), (44.999, 0.2), (45.0, 0.1)]
    for slope, exp in bs_checks:
        got = bank_slope_score(slope)
        if not approx(got, exp):
            errors.append(f"bank_slope_score({slope})={got} != {exp}")
    bsi = m["bank_slope_input"]
    from core.real_sources import (FT_TO_M, NC_LIDAR_NATIVE_RESOLUTION_FT,
                                   NC_LIDAR_SOURCE_CRS_EPSG)
    bank_constants = {
        "source_resolution_ft": NC_LIDAR_NATIVE_RESOLUTION_FT,
        "source_resolution_m": NC_LIDAR_NATIVE_RESOLUTION_FT * FT_TO_M,
        "source_crs_epsg": NC_LIDAR_SOURCE_CRS_EPSG,
        "profile_half_width_m": BANK_XS_HALF_WIDTH_M,
        "flow_direction_reach_m": 2 * BANK_XS_TANGENT_REACH_M,
        "center_search_m": BANK_XS_CENTER_SEARCH_M,
        "rolling_run_m": BANK_XS_WINDOW_M,
        "bank_search_m": BANK_XS_BANK_LIMIT_M,
        "start_offset_m": BANK_XS_START_OFFSET_M,
    }
    for name, got in bank_constants.items():
        expected = float(bsi[name])
        if not approx(float(got), expected, 1e-9):
            errors.append(f"bank_slope_input.{name}: code {got} != model {expected}")
    d = np.linspace(0.0, 2 * BANK_XS_HALF_WIDTH_M, 101)
    mid = BANK_XS_HALF_WIDTH_M
    asymmetric = np.where(
        d < mid, (mid - d) * math.tan(math.radians(10.0)),
        (d - mid) * math.tan(math.radians(30.0)))
    got = bank_slope_from_profile(d, asymmetric)
    if got is None or not approx(got, 20.0, 0.05):
        errors.append(f"bank_slope profile metric asymmetric 10/30 deg={got} != 20")
    flat = bank_slope_from_profile(d, np.zeros_like(d))
    if flat is None or not approx(flat, 0.0):
        errors.append(f"bank_slope profile metric flat={flat} != 0")

    # 6) velocity transport-favorability Gaussian (Flow-side, M5) — previously
    # undocumented in model.json and unguarded, so its constants could drift
    # silently while the checker stayed green.
    vt = m["curves"]["velocity_transport_favorability"]
    center, width = float(vt["center"]), float(vt["width"])
    for v in (0.0, 0.3, center, 1.5, 2.5):
        expected = math.exp(-(((v - center) / width) ** 2))
        got = velocity_transport_favorability(v)
        if not approx(got, expected, 1e-9):
            errors.append(f"velocity_transport_favorability({v})={got} != {expected} "
                          f"(model center={center}, width={width})")
    # A missing velocity takes the lowest favorability in the batch (2.5 m/s here).
    flow = compute_subscore(pd.DataFrame(
        {"flow_velocity_ms": [center, 0.3, 2.5, float("nan")]}), FLOW_WEIGHTS)
    if not (approx(flow[3], 0.0) and approx(flow[2], 0.0) and flow[1] > 0):
        errors.append(f"missing velocity is not the batch's lowest favorability: {list(flow)}")

    # 7) hard gates — probe the gate actually used (apply_hard_gates) against the
    # model.json thresholds: velocity strictly < max, width inclusive [min, max],
    # ownership strictly > min_exclusive.
    hg = m["hard_gates"]
    vmax = float(hg["flow_velocity_ms_max"])
    wmin, wmax = float(hg["channel_width_m_min"]), float(hg["channel_width_m_max"])
    own_min = float(hg["land_ownership_min_exclusive"])
    probe = pd.DataFrame({
        #                      keep   drop   keep  drop        keep  drop        keep       drop     keep
        "flow_velocity_ms":  [vmax - 1e-6, vmax, 1.0, 1.0,      1.0, 1.0,        1.0,       1.0, float("nan")],
        "channel_width_m":   [5.0,   5.0,  wmin, wmin - 1e-6,  wmax, wmax + 1e-6, 5.0,      5.0,     5.0],
        "land_ownership":    [0.5,   0.5,  0.5,  0.5,          0.5,  0.5,        own_min + 1e-6, own_min, 0.5],
    })
    kept = set(apply_hard_gates(probe).index)
    if kept != {0, 2, 4, 6, 8}:
        errors.append(f"hard gates: expected to keep rows {{0,2,4,6,8}} of the probe, kept {sorted(kept)} "
                      f"(velocity<{vmax} strict or missing, width [{wmin},{wmax}] inclusive, ownership>{own_min})")

    # 7b) navigability gate (fix-pass-2 Phase 3) — boundary semantics: <= gate
    # distance drops, > passes, NaN (no NWN data) passes. Checked against both
    # the live gate (apply_hard_gates) and the parity helper + constant.
    from core.feasibility import NAVIGABLE_GATE_M, passes_hard_gates
    nav_gate = float(hg["navigable_waterway_min_distance_m"])
    if not approx(NAVIGABLE_GATE_M, nav_gate):
        errors.append(f"NAVIGABLE_GATE_M {NAVIGABLE_GATE_M} != model {nav_gate}")
    nav_probe = pd.DataFrame({
        "flow_velocity_ms": [1.0, 1.0, 1.0, 1.0],
        "channel_width_m": [5.0, 5.0, 5.0, 5.0],
        "land_ownership": [0.5, 0.5, 0.5, 0.5],
        #                   drop      drop       keep            keep (NaN)
        "navigable_dist_m": [50.0, nav_gate, nav_gate + 1e-6, float("nan")],
    })
    nav_kept = set(apply_hard_gates(nav_probe).index)
    if nav_kept != {2, 3}:
        errors.append(f"navigable gate: expected to keep rows {{2,3}}, kept {sorted(nav_kept)} "
                      f"(<= {nav_gate} m drops, NaN passes)")
    if passes_hard_gates(navigable_dist_m=nav_gate) or not passes_hard_gates(navigable_dist_m=nav_gate + 1e-6):
        errors.append("passes_hard_gates navigable boundary diverges from apply_hard_gates")

    # 8) spacing — pipeline default and the explorer's JS constants
    spacing = m["spacing_m"]
    code_spacing = inspect.signature(generate_candidates).parameters["spacing_m"].default
    if code_spacing != spacing["pipeline_along_stream"]:
        errors.append(f"spacing pipeline_along_stream: code default {code_spacing} != "
                      f"model {spacing['pipeline_along_stream']}")
    try:
        js = open(EXPLORE_HTML).read()
        js_checks = [
            (r"SAME_STREAM_SPACE\s*=\s*(\d+)", spacing["explorer_same_stream"], "explorer_same_stream"),
            (r"CROSS_STREAM_SPACE\s*=\s*(\d+)", spacing["explorer_cross_stream"], "explorer_cross_stream"),
            (r"CATCH_EFFICIENCY\s*=\s*([\d.]+)", m["occlusion"]["catch_efficiency_eta"], "occlusion eta"),
        ]
        for pattern, model_val, label in js_checks:
            match = re.search(pattern, js)
            if not match:
                errors.append(f"{label}: constant not found in dashboard/explore/index.html")
            elif not approx(float(match.group(1)), float(model_val), 1e-9):
                errors.append(f"{label}: explorer JS {match.group(1)} != model {model_val}")
    except OSError as e:
        errors.append(f"explorer HTML unreadable for spacing/occlusion check: {e}")

    # 9) width-order fallback — probe get_channel_width on a stream lacking any
    # width attribute and compare against the model.json formula.
    formula = m["width_order_fallback"]["formula"]
    for order in (1, 2, 3, 4, 5):
        sg = gpd.GeoDataFrame(
            {"stream_order": [order], "geometry": [LineString([(0, 0), (100, 0)])]},
            crs="EPSG:32617",
        )
        got = get_channel_width(Point(50, 5), sg)
        expected = eval(formula, {"__builtins__": {}}, {"min": min, "order": order})
        if not approx(got, expected, 1e-9):
            errors.append(f"width_order_fallback(order={order}): code {got} != formula {expected}")

    # 10) impact proximity curves (live since fix-pass-2 Phase 1) — functional
    # probes: evaluate each scoring function on synthetic geometry and compare
    # against the model.json formula/constants.
    pc = m["proximity_curves"]
    from core import inverse_distance_score
    from core.impact import (PROTECTION_WEIGHTS, protected_area_score_from_gdf,
                             water_intake_score)
    from shapely.geometry import Polygon

    # superfund / cso share the inverse-distance curve
    for curve_name in ("superfund_score", "cso_density"):
        half = float(pc[curve_name]["half_decay_m"])
        for d in (0.0, half, 3 * half):
            src = gpd.GeoDataFrame(geometry=[Point(d, 0.0)], crs="EPSG:32617")
            got = inverse_distance_score(Point(0.0, 0.0), src, half)
            expected = 1.0 / (1.0 + (d / half) ** 2)
            if not approx(got, expected, 1e-9):
                errors.append(f"{curve_name} inverse-distance({d} m)={got} != {expected}")

    # Municipal litter complaints use the same Cauchy decay, but distance is to
    # the candidate catchment boundary and the sum is divided by catchment area.
    litter_curve = pc["litter_complaint_density"]
    from core.region_sources import (LITTER_HALF_DECAY_M,
                                     litter_density_from_points)
    litter_half = float(litter_curve["half_decay_m"])
    if not approx(LITTER_HALF_DECAY_M, litter_half):
        errors.append(f"litter half_decay code {LITTER_HALF_DECAY_M} != model {litter_half}")
    catchment = Polygon([(-1, -1), (1, -1), (1, 1), (-1, 1)])
    complaints = gpd.GeoSeries([Point(0, 0), Point(1 + litter_half, 0)],
                               crs="EPSG:32617")
    got = litter_density_from_points(catchment, 2.0, complaints)
    expected = (1.0 + 1.0 / (1.0 + (litter_half / litter_half) ** 2)) / 2.0
    if not approx(got, expected, 1e-9):
        errors.append(f"litter complaint decay/density={got} != {expected}")

    # protected areas: designation table + decay
    pa = pc["protected_area_score"]
    if {k: float(v) for k, v in pa["designation_weights"].items()} != PROTECTION_WEIGHTS:
        errors.append("protected_area designation_weights: model != core.impact.PROTECTION_WEIGHTS")
    sig = inspect.signature(protected_area_score_from_gdf)
    if not approx(float(sig.parameters["distance_km"].default), float(pa["buffer_km"])):
        errors.append(f"protected_area buffer_km: code default "
                      f"{sig.parameters['distance_km'].default} != model {pa['buffer_km']}")
    sq = Polygon([(9000, -500), (10000, -500), (10000, 500), (9000, 500)])  # centroid 9.5 km east
    for desig, w in [("State Park", 0.7), ("Something Unlisted", float(pa["default_designation_weight"]))]:
        padus = gpd.GeoDataFrame({"designation": [desig], "geometry": [sq]}, crs="EPSG:32617")
        got = protected_area_score_from_gdf(Point(0.0, 0.0), padus)
        expected = w * (1.0 / (1.0 + 9.5 / float(pa["decay_km"])))
        if not approx(got, expected, 1e-9):
            errors.append(f"protected_area_score({desig})={got} != {expected}")

    # water intakes: exp decay + 50 km cutoff
    wi = pc["water_intake_score"]
    sig = inspect.signature(water_intake_score)
    if not approx(float(sig.parameters["max_dist_km"].default), float(wi["max_dist_km"])):
        errors.append(f"water_intake max_dist_km: code default "
                      f"{sig.parameters['max_dist_km'].default} != model {wi['max_dist_km']}")
    for d_km, in_range in ((5.0, True), (30.0, True), (55.0, False)):
        gdfi = gpd.GeoDataFrame(geometry=[Point(d_km * 1000.0, 0.0)], crs="EPSG:32617")
        got = water_intake_score(Point(0.0, 0.0), gdfi)
        expected = math.exp(-d_km / float(wi["decay_km"])) if in_range else 0.0
        if not approx(got, expected, 1e-9):
            errors.append(f"water_intake_score(d={d_km} km)={got} != {expected}")

    # The region query must reach that cutoff on all four sides of the box.
    from core.real_sources import intake_query_bbox
    from core.region_sources import haversine_km
    w, s, e, n_lat = box = (-82.0, 36.3, -81.8, 36.5)
    qw, qs, qe, qn = intake_query_bbox(box, float(wi["max_dist_km"]))
    for side, reach in (("west", haversine_km(n_lat, w, n_lat, qw)),
                        ("east", haversine_km(n_lat, e, n_lat, qe)),
                        ("south", haversine_km(s, w, qs, w)),
                        ("north", haversine_km(n_lat, w, qn, w))):
        if reach < float(wi["max_dist_km"]):
            errors.append(f"intake query reaches {reach:.1f} km {side}, "
                          f"less than {wi['max_dist_km']} km")

    # 10b) EJ index: a block group with no residents is not ranked
    from core.impact import demographic_index
    acs = pd.DataFrame({f"C17002_00{i}E": [100 if i == 1 else 10 * k for k in range(3)]
                        for i in range(1, 8)})
    acs["B03002_001E"], acs["B03002_003E"] = [100, 100, 0], [20, 80, 0]
    got = demographic_index(acs)
    if not (pd.isna(got[2]) and list(got[:2]) == [0.75, 0.75]):
        errors.append(f"demographic_index with an empty block group={list(got)}")

    # 11) flood regressions (SIR 2014-5030 Table 7) — functional probes against
    # the model.json coefficient sets, inside each equation's domain.
    fr = m["flood_regressions"]
    from core.real_sources import (KM2_TO_MI2, flood_q10_cfs_sir2014,
                                   flood_q10_cfs_sir2014_hr4)
    c_small = fr["sir2014_hr1"]["coeffs"]["small"]
    c_large = fr["sir2014_hr1"]["coeffs"]["large"]
    for da_km2, imp, c in ((40.0, 30.0, c_large), (2.0, 15.0, c_small)):
        da_mi2 = da_km2 * KM2_TO_MI2
        expected = c[0] * da_mi2 ** c[1] * 10 ** (c[2] * imp)
        got = flood_q10_cfs_sir2014(da_km2, imp)
        if not approx(got, expected, 1e-6):
            errors.append(f"flood HR1(DA={da_km2} km2, IMP={imp})={got} != {expected}")
    c4 = fr["sir2014_hr4"]["coeffs"]
    for da_km2, imp, i24 in ((10.0, 20.0, 8.5), (2.0, 5.0, 10.8)):
        da_mi2 = da_km2 * KM2_TO_MI2
        expected = c4[0] * da_mi2 ** c4[1] * 10 ** (c4[2] * imp) * 10 ** (c4[3] * i24)
        got = flood_q10_cfs_sir2014_hr4(da_km2, imp, i24)
        if not approx(got, expected, 1e-6):
            errors.append(f"flood HR4(DA={da_km2} km2, IMP={imp}, I24={i24})={got} != {expected}")
    if flood_q10_cfs_sir2014_hr4(10.0, 20.0, None) is not None:
        errors.append("flood HR4 must return None without I24H50Y (no guessed constant)")

    # 12) land-ownership classifier — model table == code table, plus mapping
    lo = m["land_ownership"]
    from core import real_sources as rs
    from core.real_sources import (_PRIVATE_OWNER_MARKERS, _PUBLIC_OWNER_HINTS,
                                   land_ownership_from_owner)
    for name in ("nc_counties", "park_before", "park_kinds", "park_after"):
        if tuple(lo[name]) != getattr(rs, f"_{name.upper()}"):
            errors.append(f"land_ownership {name}: model != core.real_sources")
    if len(set(lo["nc_counties"])) != 100:
        errors.append("land_ownership nc_counties: expected the 100 NC counties")
    if tuple(lo["public_owner_hints"]) != _PUBLIC_OWNER_HINTS:
        errors.append("land_ownership public_owner_hints: model != core.real_sources")
    if tuple(lo["private_owner_markers"]) != _PRIVATE_OWNER_MARKERS:
        errors.append("land_ownership private_owner_markers: model != core.real_sources")
    checks = [("TOWN OF BOONE", lo["public_value"]),
              ("SMITH SUSAN PARKER", lo["unknown_value"]),
              ("REYNOLDS PARK LLC", lo["unknown_value"]),
              ("SMITH FAMILY TRUST", lo["unknown_value"]),
              ("WAKE COUNTY", lo["public_value"]),
              ("WAKE COUNTY FARM BUREAU", lo["unknown_value"]),
              ("NCDOT", lo["public_value"]),
              ("N C DEPT OF TRANSPORTATION", lo["public_value"]),
              ("PARK JAE", lo["unknown_value"]),
              ("PARKS DEPRIEST", lo["unknown_value"]),
              ("PARK & RECTOR JOHN", lo["unknown_value"]),
              ("PARKS & RECREATION COMM", lo["public_value"]),
              ("PARKS DEPT", lo["public_value"]),
              ("PILOT MTN STATE PARK", lo["public_value"]),
              (None, lo["unknown_value"])]
    for owner, exp in checks:
        got = land_ownership_from_owner(owner)
        if not approx(got, float(exp)):
            errors.append(f"land_ownership_from_owner({owner!r})={got} != {exp}")

    if errors:
        print("MODEL DRIFT DETECTED:")
        for e in errors:
            print("  -", e)
        sys.exit(1)
    print(f"model.json matches code: {n} parameters; validated param+subscore weights, "
          "runoff formula, velocity feasibility/transport curves, channel-width and "
          "bank-slope curves/input metric, "
          "hard gates, spacing + occlusion constants (pipeline & explorer), the "
          "width-order fallback, the impact proximity curves "
          "(superfund/cso/litter inverse-distance, PAD-US designation weights, "
          "intake decay and query reach), the EJ ranking rule, "
          "the SIR 2014-5030 HR1/HR4 flood regressions, and the land-ownership "
          "classifier table.")
    sys.exit(0)


if __name__ == "__main__":
    main()
