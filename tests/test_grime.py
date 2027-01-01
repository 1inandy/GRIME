"""
GRIME property tests (L9 / Phase 6).

Cheap, deterministic invariants over the real scoring code — no network, no pysheds.
Run: pytest -q
"""
import os
import sys
import math

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.scoring import (
    compute_subscore, compute_composite_score, apply_hard_gates, optimize_weights,
    summarize_provenance,
)
from core.generation import GENERATION_WEIGHTS
import core.generation as generation
from core.flow import (
    FLOW_WEIGHTS, compute_flow_velocity, velocity_feasibility,
    velocity_transport_favorability, estimate_runoff_coefficient,
)
from core.feasibility import FEASIBILITY_WEIGHTS, channel_width_score, get_channel_width
from core.impact import (
    IMPACT_WEIGHTS, estimate_estuary_distance_km, estimate_beach_distance_km,
    _area_weighted_index,
)
import geopandas as gpd
from shapely.geometry import box, Point, LineString


# ── 27 parameters, weights normalized ────────────────────────────────

def test_parameter_count_is_27():
    n = (len(GENERATION_WEIGHTS) + len(FLOW_WEIGHTS)
         + len(IMPACT_WEIGHTS) + len(FEASIBILITY_WEIGHTS))
    assert n == 27


@pytest.mark.parametrize("w", [GENERATION_WEIGHTS, FLOW_WEIGHTS, IMPACT_WEIGHTS, FEASIBILITY_WEIGHTS])
def test_family_weights_sum_to_one(w):
    assert abs(sum(w.values()) - 1.0) < 1e-9


# ── composite ∈ [0,100] ──────────────────────────────────────────────

def _synthetic_df(n=40, seed=0):
    rng = np.random.default_rng(seed)
    cols = list(GENERATION_WEIGHTS) + list(FLOW_WEIGHTS) + list(IMPACT_WEIGHTS) + list(FEASIBILITY_WEIGHTS)
    df = pd.DataFrame({c: rng.uniform(0, 100, n) for c in cols})
    # keep feasibility gate columns in valid ranges so rows survive
    df["flow_velocity_ms"] = rng.uniform(0.1, 2.0, n)
    df["channel_width_m"] = rng.uniform(1.0, 20.0, n)
    df["land_ownership"] = rng.choice([0.5, 1.0], n)
    return df


def test_composite_in_range():
    scored = compute_composite_score(_synthetic_df())
    assert (scored["composite_score"] >= 0).all()
    assert (scored["composite_score"] <= 100).all()
    for col in ["generation_score", "flow_score", "impact_score", "feasibility_score"]:
        assert (scored[col] >= 0).all() and (scored[col] <= 100).all()


# ── C2: constant columns dropped + renormalized; all-constant → 50 ────

def test_subscore_drops_constant_column():
    df = pd.DataFrame({k: [5.0] * 7 for k in GENERATION_WEIGHTS})
    df["impervious_pct"] = [10, 20, 30, 40, 50, 60, 70]  # one varies
    ss = compute_subscore(df, GENERATION_WEIGHTS)
    assert ss.min() == 0.0 and ss.max() == 100.0  # spans full range off the one varying col


def test_subscore_all_constant_is_neutral_50():
    df = pd.DataFrame({k: [5.0] * 5 for k in GENERATION_WEIGHTS})
    ss = compute_subscore(df, GENERATION_WEIGHTS)
    assert (ss == 50.0).all()


# ── hard gates remove the right rows ─────────────────────────────────

def test_hard_gates_remove_rows():
    df = pd.DataFrame({
        "flow_velocity_ms": [0.5, 5.0, 0.5, 0.5],   # row1 too fast
        "channel_width_m":  [5.0, 5.0, 80.0, 5.0],  # row2 too wide
        "land_ownership":   [0.5, 0.5, 0.5, 0.0],   # row3 private
    })
    kept = apply_hard_gates(df)
    assert len(kept) == 1  # only row0 passes all gates


# ── Manning velocity monotonic in slope ──────────────────────────────

def test_manning_velocity_monotonic_in_slope():
    # DEM that drops to the east; steeper grid → higher velocity.
    class Aff:
        def __init__(self, px): self.px = px
        def __getitem__(self, i): return [self.px, 0, 0, 0, -self.px, 0][i]
    gentle = np.tile(np.linspace(10, 0, 20), (5, 1))    # 10 m drop over 19 cells
    steep = np.tile(np.linspace(100, 0, 20), (5, 1))     # 100 m drop
    fdir = np.full((5, 20), 1)  # east
    v_gentle = compute_flow_velocity(2, 2, gentle, Aff(10), 5.0, 12.5, fdir=fdir, catchment_area_km2=5.0)
    v_steep = compute_flow_velocity(2, 2, steep, Aff(10), 5.0, 12.5, fdir=fdir, catchment_area_km2=5.0)
    assert v_steep > v_gentle > 0


def test_velocity_favorability_peaked():
    assert velocity_transport_favorability(0.9) > velocity_transport_favorability(0.0)
    assert velocity_transport_favorability(0.9) > velocity_transport_favorability(2.5)


# ── occlusion is non-increasing along a river ────────────────────────

def test_occlusion_non_increasing():
    eta = 0.65
    raw = 80.0
    vals = [raw * (1 - eta) ** k for k in range(5)]   # k upstream nets
    assert all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1))


# ── H5: estuary and beach distances are decorrelated ─────────────────

def test_estuary_beach_decorrelated():
    lats = np.linspace(35.8, 36.2, 12)
    lons = np.linspace(-79.0, -78.7, 12)
    est = [estimate_estuary_distance_km(a, o) for a, o in zip(lats, lons)]
    bea = [estimate_beach_distance_km(a, o) for a, o in zip(lats, lons)]
    assert abs(np.corrcoef(est, bea)[0, 1]) < 0.99
    # estuary distance must change with latitude (the old dlat≡0 bug)
    assert abs(estimate_estuary_distance_km(35.8, -78.9) - estimate_estuary_distance_km(36.2, -78.9)) > 1.0


# ── M1: width-order fallback never trips the width gate ──────────────

def test_width_fallback_bounded():
    for o in range(1, 6):
        sg = gpd.GeoDataFrame({"stream_order": [o], "geometry": [LineString([(0, 0), (100, 0)])]},
                              crs="EPSG:32617")
        w = get_channel_width(Point(50, 5), sg)
        assert w < 50.0  # never self-trips the 50 m hard gate


# ── road density uses catchment-local road length ───────────────────

def test_road_density_clips_cached_network_to_catchment(monkeypatch):
    edges = gpd.GeoDataFrame(
        {"geometry": [
            LineString([(0, 500), (1000, 500)]),
            LineString([(2000, 500), (3000, 500)]),
        ]},
        crs="EPSG:32617",
    )
    monkeypatch.setattr(
        generation, "osm_drive_graph",
        lambda bbox, utm_crs=None: {"edges_utm": edges, "length_km": 2.0},
    )
    catchment = box(0, 0, 1000, 1000)  # 1 km² containing exactly 1 km of road
    density = generation.get_road_density(catchment, 1.0, (0, 0, 1, 1))
    assert density == pytest.approx(1.0)


# ── C4: EJ index area-weighting varies across catchments ─────────────

def test_ej_index_varies_across_catchments():
    cells = []
    for idx, (i, j) in enumerate([(0, 0), (0, 1), (1, 0), (1, 1)]):
        cells.append({"GEOID": f"BG{idx}", "demo_index": [0.1, 0.4, 0.7, 0.95][idx],
                      "geometry": box(i * 1000, j * 1000, (i + 1) * 1000, (j + 1) * 1000)})
    bg = gpd.GeoDataFrame(cells, crs="EPSG:32617")
    ej_low = _area_weighted_index(bg, Point(500, 500).buffer(300))     # low-EJ cell
    ej_high = _area_weighted_index(bg, Point(1500, 1500).buffer(900))  # high-EJ cells
    assert 0 <= ej_low <= 1 and 0 <= ej_high <= 1
    assert abs(ej_low - ej_high) > 0.05


# ── C6: optimize_weights returns a valid simplex point ───────────────

def test_optimize_weights_valid():
    df = _synthetic_df(30, seed=1)
    good = df["impact_score"].nlargest(3).index.tolist() if "impact_score" in df else None
    # ensure subscore cols exist for the optimizer
    scored = compute_composite_score(df)
    good = scored["impact_score"].nlargest(3).index.tolist()
    w = optimize_weights(scored, good, n_calls=15, random_state=1)
    assert abs(sum(w.values()) - 1.0) < 1e-9
    assert all(v > 0 for v in w.values())


# ── integration regressions ─────────────────────────────────────────

def test_build_features_passes_computed_velocity_to_feasibility(monkeypatch):
    import core.scoring as scoring

    seen = []
    monkeypatch.setattr(scoring, "get_discharge_stats", lambda: {
        "mean_q_cfs": 1.0, "median_q_cfs": 1.0, "peak_q_cfs": 1.0,
        "max_q_cfs": 1.0, "cv": 1.0, "high_flow_days": 1,
        "n_peak_records": 1,
    })
    monkeypatch.setattr(scoring, "get_drinking_water_intakes", lambda: gpd.GeoDataFrame())
    monkeypatch.setattr(scoring, "compute_flow_features", lambda row, **kwargs: {
        "usgs_mean_q_cfs": 1.0, "flow_velocity_ms": 2.4, "stream_order": 2,
        "catchment_area_km2": 1.0, "flood_q10_cfs": 1.0,
        "seasonal_cv": 1.0, "runoff_coeff_C": 0.2,
    })

    def fake_feasibility(row, **kwargs):
        seen.append(row.get("flow_velocity_ms"))
        return {
            "road_access_score": 1.0, "channel_width_score": 1.0,
            "velocity_feasibility": velocity_feasibility(row["flow_velocity_ms"]),
            "land_ownership": 1.0, "bank_slope_score": 1.0,
            "bridge_proximity_bonus": 0.0,
        }

    monkeypatch.setattr(scoring, "compute_feasibility_features", fake_feasibility)
    monkeypatch.setattr(
        scoring, "compute_generation_features",
        lambda *args, **kwargs: {k: 1.0 for k in GENERATION_WEIGHTS},
    )
    monkeypatch.setattr(
        scoring, "compute_impact_features",
        lambda *args, **kwargs: {k: 1.0 for k in IMPACT_WEIGHTS},
    )

    candidates = gpd.GeoDataFrame([{
        "geometry": Point(700000, 4000000), "lat": 36.0, "lon": -79.0,
        "catchment_area_km2": 1.0,
    }], crs="EPSG:32617")
    scoring.build_all_features(candidates, (-79.1, 35.9, -78.8, 36.1))
    assert seen == [2.4]


def test_build_features_passes_generated_impervious_to_flow(monkeypatch):
    import core.scoring as scoring

    seen = []
    monkeypatch.setattr(scoring, "get_discharge_stats", lambda: {
        "mean_q_cfs": 1.0, "median_q_cfs": 1.0, "peak_q_cfs": 1.0,
        "max_q_cfs": 1.0, "cv": 1.0, "high_flow_days": 1,
        "n_peak_records": 1,
    })
    monkeypatch.setattr(scoring, "get_drinking_water_intakes", lambda: gpd.GeoDataFrame())
    monkeypatch.setattr(
        scoring, "compute_generation_features",
        lambda *args, **kwargs: {
            **{k: 1.0 for k in GENERATION_WEIGHTS},
            "impervious_pct": 70.0,
        },
    )

    def fake_flow(row, **kwargs):
        seen.append(row.get("impervious_pct"))
        return {
            "usgs_mean_q_cfs": 1.0, "flow_velocity_ms": 1.0, "stream_order": 2,
            "catchment_area_km2": 1.0, "flood_q10_cfs": 1.0,
            "seasonal_cv": 1.0, "runoff_coeff_C": 0.68,
        }

    monkeypatch.setattr(scoring, "compute_flow_features", fake_flow)
    monkeypatch.setattr(scoring, "compute_feasibility_features", lambda *args, **kwargs: {
        "road_access_score": 1.0, "channel_width_score": 1.0,
        "velocity_feasibility": 1.0, "land_ownership": 1.0,
        "bank_slope_score": 1.0, "bridge_proximity_bonus": 0.0,
    })
    monkeypatch.setattr(
        scoring, "compute_impact_features",
        lambda *args, **kwargs: {k: 1.0 for k in IMPACT_WEIGHTS},
    )

    candidates = gpd.GeoDataFrame([{
        "geometry": Point(700000, 4000000), "lat": 36.0, "lon": -79.0,
        "catchment_area_km2": 1.0,
    }], crs="EPSG:32617")
    scoring.build_all_features(candidates, (-79.1, 35.9, -78.8, 36.1))
    assert seen == [70.0]


def test_candidate_detail_keyed_on_rank_survives_resort(monkeypatch):
    """H4 regression: detail lookup is keyed on the stable `rank` property, so a
    sorted/filtered list request can never remap which site a detail id means
    (the old positional-index lookup did exactly that)."""
    import asyncio
    import api.main as api

    features = [
        {
            "type": "Feature", "geometry": {"type": "Point", "coordinates": [0, 0]},
            "properties": {"composite_score": 90, "generation_score": 10,
                           "rank": 1, "segment_id": 11},
        },
        {
            "type": "Feature", "geometry": {"type": "Point", "coordinates": [1, 1]},
            "properties": {"composite_score": 80, "generation_score": 99,
                           "rank": 2, "segment_id": 48},
        },
    ]
    monkeypatch.setattr(
        api, "load_candidates",
        lambda force_mock=False: {"type": "FeatureCollection", "features": features},
    )

    before = asyncio.run(api.get_candidate_detail(1))
    # a re-sorted list must not change what detail id 1 refers to
    asyncio.run(api.get_candidates(min_score=None, top_n=None, subscore="generation_score"))
    after = asyncio.run(api.get_candidate_detail(1))
    assert before["location"] == after["location"] == [0, 0]
    assert before["segment_id"] == after["segment_id"] == 11

    # unknown rank → 404, not a positional hit
    resp = asyncio.run(api.get_candidate_detail(0))
    assert getattr(resp, "status_code", 200) == 404


def test_candidate_detail_round_trip_on_shipped_data():
    """Every shipped feature must be retrievable by its rank and return its own
    segment_id — the exact round-trip the positional bug broke."""
    import asyncio
    import api.main as api

    feats = api.load_candidates().get("features", [])
    if not feats:
        pytest.skip("no shipped dataset present")
    for f in (feats[0], feats[len(feats) // 2], feats[-1]):
        rank = f["properties"]["rank"]
        detail = asyncio.run(api.get_candidate_detail(rank))
        assert detail["rank"] == rank
        assert detail["segment_id"] == f["properties"].get("segment_id")
        assert detail["location"] == f["geometry"]["coordinates"]


def test_write_geojson_refuses_to_overwrite_live_artifact(tmp_path):
    """The frozen live-pipeline dataset must never be silently replaced: any
    write targeting a file that carries the live-provenance note exits before
    touching it unless --force is passed."""
    import json as _json
    import scripts.score_candidates as sc

    live = tmp_path / "candidates.geojson"
    live.write_text(_json.dumps({
        "type": "FeatureCollection",
        "note": "Scored by scripts/score_candidates.py (live pipeline). ...",
        "features": [],
    }))
    assert sc.is_live_artifact(live)

    with pytest.raises(SystemExit) as excinfo:
        # guard fires before the payload is touched, so a placeholder is fine
        sc.write_geojson(object(), "offline", out=live)
    assert "REFUSING" in str(excinfo.value)
    # the live file is untouched
    assert "live pipeline" in live.read_text()

    # a non-live note is not protected
    plain = tmp_path / "other.geojson"
    plain.write_text(_json.dumps({"type": "FeatureCollection", "note": "offline", "features": []}))
    assert not sc.is_live_artifact(plain)


def test_written_geojson_provenance_reports_actual_split(tmp_path):
    """The output's top-level provenance block must state which parameters really
    varied vs sat constant in that run — computed from the data, not asserted."""
    import json as _json
    import scripts.score_candidates as sc

    rows = []
    for i in range(3):
        rows.append({
            "geometry": Point(-78.9 + i * 0.01, 36.0),
            "composite_score": 50.0 + i,
            "stream_name": "Test Creek", "segment_id": i,
            "population_density": 100.0 + i,   # varies
            "impervious_pct": 35.0,            # constant fallback
        })
    gdf = gpd.GeoDataFrame(rows, crs="EPSG:4326")
    out = tmp_path / "scored.geojson"
    sc.write_geojson(gdf, "offline", out=out)

    data = _json.load(open(out))
    prov = data["provenance"]
    assert prov["mode"] == "offline"
    assert "population_density" in prov["varying"]
    assert "impervious_pct" in prov["constant"]
    assert "varied per-candidate" in data["note"]
    assert "impervious_pct" in data["note"]


def test_summarize_provenance_does_not_claim_live(capsys):
    """Regression: varying parameters were previously printed as '(live)', which
    mislabeled offline synthetic runs as live data."""
    df = pd.DataFrame({
        "population_density": [1.0, 2.0],
        "impervious_pct": [35.0, 35.0],
    })
    result = summarize_provenance(df)
    out = capsys.readouterr().out
    assert "(live)" not in out
    assert result["varying"] == ["population_density"]
    assert result["constant"] == ["impervious_pct"]


def test_offline_default_output_is_not_the_live_path():
    """Regression for the audit's H-severity finding: the default (offline) run
    must not target mock_data/candidates.geojson."""
    import scripts.score_candidates as sc
    assert sc.OFFLINE_OUT != sc.LIVE_OUT
    assert sc.LIVE_OUT.name == "candidates.geojson"
    assert "offline" in sc.OFFLINE_OUT.name


def test_effective_weights_drop_constant_params(monkeypatch):
    """/api/weights must report effective weight 0.0 for constant-fallback
    parameters and renormalize the survivors (mirrors core.scoring)."""
    import asyncio
    import api.main as api

    features = []
    for i in range(4):
        props = {k: 0.0 for fam in api.NOMINAL_PARAMETER_WEIGHTS.values() for k in fam}
        props["population_density"] = 100.0 + i     # varies
        props["road_density_km_km2"] = 2.0 + i      # varies
        features.append({"type": "Feature",
                         "geometry": {"type": "Point", "coordinates": [i, i]},
                         "properties": props})
    monkeypatch.setattr(
        api, "load_candidates",
        lambda force_mock=False: {"type": "FeatureCollection", "features": features},
    )

    out = asyncio.run(api.get_weights())
    eff = out["parameter_weights_effective"]["generation"]
    # constant params carry zero effective weight
    assert eff["impervious_pct"] == 0.0 and eff["cso_density"] == 0.0
    # survivors renormalized: 0.18 and 0.10 -> 0.18/0.28 and 0.10/0.28
    assert abs(eff["population_density"] - 0.18 / 0.28) < 1e-6
    assert abs(eff["road_density_km_km2"] - 0.10 / 0.28) < 1e-6
    assert "impervious_pct" in out["inert_parameters"]["generation"]
    # nominal weights still present and unchanged
    assert out["parameter_weights"]["generation"]["impervious_pct"] == 0.20


def test_missing_seasonal_cv_earns_no_steadiness_credit():
    """seasonal_cv is inverted, so a missing value must not read as CV 0."""
    import numpy as np
    from core.scoring import compute_subscore
    df = pd.DataFrame({"seasonal_cv": [0.2, 0.6, np.nan],
                       "usgs_mean_q_cfs": [1.0, 2.0, 1.0]})
    steady, variable, missing = compute_subscore(
        df, {"seasonal_cv": 0.5, "usgs_mean_q_cfs": 0.5})
    assert steady == pytest.approx(50.0)
    assert missing == pytest.approx(0.0)
    assert variable == pytest.approx(50.0)
    # Nothing measured, or one shared value: the column still drops out.
    for col in ([np.nan] * 3, [0.4, 0.4, np.nan]):
        df["seasonal_cv"] = col
        assert list(compute_subscore(
            df, {"seasonal_cv": 0.5, "usgs_mean_q_cfs": 0.5})) == pytest.approx([0, 100, 0])


@pytest.mark.parametrize("col", ["seasonal_cv", "estuary_dist_km", "beach_dist_km"])
def test_missing_inverted_parameter_earns_no_credit(col):
    import numpy as np
    from core.scoring import compute_subscore, varying_params
    df = pd.DataFrame({col: [1.0, 3.0, np.nan]})
    assert list(compute_subscore(df, {col: 1.0})) == pytest.approx([100, 0, 0])
    assert varying_params(df) == [col]
    assert varying_params(pd.DataFrame({col: [2.0, np.nan]})) == []


def test_missing_velocity_passes_the_gate_and_earns_no_credit():
    import numpy as np
    from core.scoring import compute_subscore, varying_params
    df = pd.DataFrame({"flow_velocity_ms": [2.99, 3.0, np.nan]})
    assert list(apply_hard_gates(df).index) == [0, 2]
    # The curve is peaked: the fastest measured site has the lowest favorability,
    # and a missing value ties with it rather than with the slowest.
    w = {"flow_velocity_ms": 1.0}
    best, slow, fast, missing = compute_subscore(
        pd.DataFrame({"flow_velocity_ms": [0.9, 0.3, 2.5, np.nan]}), w)
    assert best == 100 and 0 < slow < 100 and fast == missing == 0
    # Nothing measured, or one shared value: the column drops out, and the list of
    # varying parameters says so.
    for col in ([np.nan] * 3, [None] * 3, [0.4, 0.4, np.nan]):
        df = pd.DataFrame({"flow_velocity_ms": col, "usgs_mean_q_cfs": [1.0, 2.0, 1.0]})
        assert list(compute_subscore(
            df, {**w, "usgs_mean_q_cfs": 1.0})) == pytest.approx([0, 100, 0])
        assert varying_params(df) == ["usgs_mean_q_cfs"]


# ── EJ index: block groups with no residents ─────────────────────────

def _acs(rows):
    """ACS rows from (residents, non-Hispanic white, low-income of 100)."""
    return pd.DataFrame([{
        "GEOID": f"BG{i}", "B01003_001E": r, "B03002_001E": r, "B03002_003E": w,
        "C17002_001E": 100 if r else 0, "C17002_002E": low,
        **{f"C17002_00{k}E": 0 for k in range(3, 8)}}
        for i, (r, w, low) in enumerate(rows)])


def test_empty_block_group_is_not_ranked():
    from core.impact import demographic_index
    people = [(100, 90, 10), (100, 50, 30), (100, 10, 60)]
    got = demographic_index(_acs(people + [(0, 0, 0)]))
    assert pd.isna(got[3])
    assert list(got[:3]) == list(demographic_index(_acs(people)))
    assert demographic_index(_acs(people + [(0, 0, 0)]), rank_empty=True)[3] == 0.625
    # Residents without a poverty count (group quarters) stay ranked.
    dorm = _acs(people)
    dorm.loc[0, ["C17002_001E", "C17002_002E"]] = 0
    assert demographic_index(dorm).notna().all()


def test_empty_block_group_has_no_weight_in_the_catchment():
    from core.impact import attach_demographic_index, demographic_index
    from core.region_sources import area_weighted
    acs = _acs([(100, 90, 10), (0, 0, 0)])
    acs["demo_index"] = demographic_index(acs)
    bg = attach_demographic_index(gpd.GeoDataFrame(
        {"GEOID": ["BG0", "BG1", "BG9"]}, crs="EPSG:32617",
        geometry=[box(i * 1000, 0, (i + 1) * 1000, 1000) for i in range(3)]), acs)
    assert bg["demo_index"][0] == bg["demo_index"][2] == 1.0    # BG9: no row, the mean
    half, empty = Point(1000, 500).buffer(300), Point(1500, 500).buffer(300)
    assert area_weighted(bg, half, "demo_index") == pytest.approx(1.0)
    assert _area_weighted_index(bg, half) == pytest.approx(1.0)
    assert area_weighted(bg, empty, "demo_index") is None


def test_unpopulated_catchment_is_missing_not_neutral(monkeypatch):
    import core.impact as impact
    bg = gpd.GeoDataFrame({"demo_index": [float("nan")]}, geometry=[box(0, 0, 9e3, 9e3)],
                          crs="EPSG:32617")
    monkeypatch.setattr(impact, "_fetch_county_demographics", lambda *a: bg)
    for name in ("get_protected_area_score", "get_tourism_amenity_density"):
        monkeypatch.setattr(impact, name, lambda *a, **k: 0.0)
    row = pd.Series({"geometry": Point(4500, 4500), "catchment_area_km2": 1.0})
    assert pd.isna(impact.compute_impact_features(row)["ej_index"])


# ── DEM usability: a blank answer is a failure, never "no streams here" ──

def _valley(n=60):
    rows, cols = np.mgrid[0:n, 0:n]
    return 100.0 + 0.5 * rows + np.abs(cols - n / 2)


def test_dem_coverage_accepts_reprojected_and_coastal_boxes():
    from core.pipeline import dem_coverage
    assert dem_coverage(_valley()) == 1.0
    corners = _valley()
    corners[:4] = np.nan                                 # reprojection wedge, ~7%
    assert dem_coverage(corners) == pytest.approx(56 / 60)
    sea = _valley()
    sea[:40] = 0.0                                       # filled sea is data
    assert dem_coverage(sea) == 1.0
    part = _valley()
    part[:3] = -9999.0                                   # a nodata strip, 5%
    assert dem_coverage(part, -9999.0) == pytest.approx(57 / 60)


@pytest.mark.parametrize("fill", [np.nan, -9999.0, -3.4e38, 0.0])
def test_dem_coverage_rejects_blank_grids(fill):
    from core.pipeline import UnusableDEM, dem_coverage
    with pytest.raises(UnusableDEM):
        dem_coverage(np.full((20, 20), fill))


@pytest.mark.parametrize("rows, pct", [(54, "10%"), (20, "67%"), (9, "85%")])
def test_dem_coverage_rejects_an_incomplete_grid(rows, pct):
    from core.pipeline import UnusableDEM, dem_coverage
    z = _valley()
    z[:rows] = np.nan
    with pytest.raises(UnusableDEM, match=pct):
        dem_coverage(z)


def _fake_py3dep(monkeypatch, answers):
    """py3dep.get_map returning each grid in turn; notes the cache switch."""
    import types
    rioxarray = pytest.importorskip("rioxarray")  # noqa: F841 (registers .rio)
    xr = pytest.importorskip("xarray")
    seen = []

    def get_map(*a, **k):
        seen.append(os.environ.get("HYRIVER_CACHE_DISABLE"))
        z = answers.pop(0)
        n = len(z)
        return xr.DataArray(
            z, dims=("y", "x"),
            coords={"y": 36.0 - np.arange(n) * 1e-4, "x": -78.9 + np.arange(n) * 1e-4},
        ).rio.write_crs("EPSG:4326")
    monkeypatch.setitem(sys.modules, "py3dep", types.SimpleNamespace(get_map=get_map))
    monkeypatch.delenv("HYRIVER_CACHE_DISABLE", raising=False)
    return seen


def test_blank_dem_is_refetched_past_the_cache(monkeypatch):
    from core import pipeline
    seen = _fake_py3dep(monkeypatch, [np.full((60, 60), np.nan), _valley()])
    dem = pipeline.fetch_dem((-78.9, 35.99, -78.89, 36.0), backoff=0)
    assert float(dem.max()) > 100.0
    assert seen == [None, "true"]
    assert "HYRIVER_CACHE_DISABLE" not in os.environ


def test_blank_dem_from_every_source_raises(monkeypatch):
    from core import pipeline
    _fake_py3dep(monkeypatch, [np.zeros((60, 60)) for _ in range(2)])

    def no_image(*a, **k):
        raise RuntimeError("blank export")
    monkeypatch.setattr(pipeline, "fetch_dem_image_server", no_image)
    with pytest.raises(RuntimeError, match="DEM fetch failed"):
        pipeline.fetch_dem((-78.9, 35.99, -78.89, 36.0), retries=2, backoff=0)


def test_blank_image_export_is_not_kept():
    pytest.importorskip("rasterio")
    from rasterio.io import MemoryFile
    from core.pipeline import _readable_tiff

    def tiff(z):
        with MemoryFile() as mem:
            with mem.open(driver="GTiff", width=60, height=60, count=1,
                          dtype="float32", nodata=-9999.0) as ds:
                ds.write(z.astype("float32"), 1)
            return mem.read()
    assert _readable_tiff(tiff(_valley()))
    assert not _readable_tiff(tiff(np.full((60, 60), -9999.0)))
