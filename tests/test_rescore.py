"""scripts/rescore_regions.py re-scores served files from stored parameters."""
import copy
import json
import os
import sys

import geopandas as gpd
import pytest
from shapely.geometry import Point, box

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import rescore_regions as rr                                    # noqa: E402

BBOX = [-79.1, 35.8, -78.7, 36.2]
FLAGSHIP = os.path.join(ROOT, "mock_data", "candidates.geojson")


@pytest.fixture(autouse=True)
def no_network(monkeypatch, tmp_path):
    """Every lookup answers from an empty private cache unless a test says else."""
    monkeypatch.setattr(rr.rs, "_CACHE_DIR", tmp_path / "wire")
    monkeypatch.setattr(rr.rs, "_CACHE_SEED", None)
    monkeypatch.setattr(rr.rs, "OFFLINE", True)
    monkeypatch.setattr(rr.rs, "PAUSE_S", 0.0)


@pytest.fixture
def doc():
    with open(FLAGSHIP) as f:
        return json.load(f)


def test_rescoring_a_current_file_changes_nothing(doc):
    """Also the staleness guard: the served flagship matches its parameters."""
    before = copy.deepcopy(doc)
    assert rr.rescore(doc, rr.FLAGSHIP_DRAWS) is False
    assert doc["features"] == before["features"]


def test_private_owner_loses_public_credit_and_ranks_follow(doc, monkeypatch):
    public = [f for f in doc["features"] if f["properties"]["land_ownership"] == 1.0]
    target = public[0]["properties"]
    at = (target.get("dem_lat", public[0]["geometry"]["coordinates"][1]))
    owner = lambda lat, lon: "STILL SUSAN M" if lat == at else None   # noqa: E731
    monkeypatch.setattr(rr.rs, "parcel_owner_at", owner)
    monkeypatch.setattr(rr.rs, "nc_parcel_owner_at", owner)
    n, score = len(doc["features"]), target["composite_score"]
    assert rr.recheck_owners(doc) == 1          # no answer leaves a site alone
    assert rr.rescore(doc, 20) is True
    assert target["land_ownership"] == 0.5 and target["composite_score"] < score
    props = [f["properties"] for f in doc["features"]]
    assert [p["rank"] for p in props] == list(range(1, n + 1))
    scores = [p["composite_score"] for p in props]
    assert scores == sorted(scores, reverse=True)


@pytest.fixture
def served(tmp_path, monkeypatch, doc):
    """One region file with a wrongly public site, plus its index entry. The
    display point is snapped away from the scored point."""
    import run_regions as runner
    doc["region"] = {"slug": "town", "state": "NC", "bbox": BBOX, "utm_epsg": 32617}
    for f in doc["features"]:
        lon, lat = f["geometry"]["coordinates"]
        f["properties"].update(dem_lat=lat, dem_lon=lon)
        f["geometry"]["coordinates"] = [lon + 0.001, lat]
    victim = next(f for f in doc["features"] if f["properties"]["land_ownership"] == 1.0)
    vlon, vlat = victim["properties"]["dem_lon"], victim["properties"]["dem_lat"]
    path = tmp_path / "town.geojson"
    path.write_text(json.dumps(doc))
    top = doc["features"][0]["properties"]
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"regions": [
        {"slug": "town", "status": "ok", "params_varying": 0, "scored_date": "old",
         "top_site": {"composite": top["composite_score"]}}]}))
    monkeypatch.setattr(runner, "OUT_DIR", tmp_path)
    monkeypatch.setattr(runner, "INDEX", index)
    monkeypatch.setattr(sys, "argv", ["rescore", "--offline", "--only", "town"])
    hook = {"on_lookup": lambda: None}

    def owner(lat, lon):
        hook["on_lookup"]()
        return "STILL SUSAN M" if (lat, lon) == (vlat, vlon) else "JONES AMY"
    monkeypatch.setattr(rr.rs, "parcel_owner_at", owner)
    monkeypatch.setattr(rr.rs, "nc_parcel_owner_at", owner)
    # a region file sits in a folder called "regions"
    folder = tmp_path / "regions"
    folder.mkdir()
    path.rename(folder / path.name)
    monkeypatch.setattr(runner, "OUT_DIR", folder)
    return folder / path.name, index, hook, runner


def test_main_updates_file_and_index_then_settles(served):
    path, index, _, _ = served
    was = json.loads(path.read_text())
    rr.main()
    now = json.loads(path.read_text())
    owners = lambda d: sum(f["properties"]["land_ownership"] == 1.0    # noqa: E731
                           for f in d["features"])
    assert owners(now) == owners(was) - 1       # an unrelated owner changes nothing
    point = lambda d: sorted(tuple(f["geometry"]["coordinates"])       # noqa: E731
                             for f in d["features"])
    assert point(now) == point(was)
    entry = json.loads(index.read_text())["regions"][0]
    assert entry["top_site"]["composite"] == now["features"][0]["properties"]["composite_score"]
    assert entry["params_varying"] == len(now["provenance"]["varying"]) > 0
    assert entry["scored_date"] == "old"
    files = path.read_bytes(), index.read_bytes()
    rr.main()
    assert (path.read_bytes(), index.read_bytes()) == files


def test_main_repairs_an_index_left_behind_by_an_interruption(served):
    path, index, _, _ = served
    stale = index.read_text()
    rr.main()
    good = json.loads(index.read_text())["regions"]
    index.write_text(stale)
    rr.main()
    assert json.loads(index.read_text())["regions"] == good


def test_main_never_overwrites_a_newer_region_run(served):
    path, index, hook, _ = served
    newer = path.read_text() + "\n"
    hook["on_lookup"] = lambda: path.write_text(newer)
    before = index.read_text()
    rr.main()
    assert path.read_text() == newer and index.read_text() == before


# ── inputs re-derived under the current rules ──

@pytest.fixture
def region(doc):
    """Ten sites shaped like a region file, two without flow data as older files
    stored them."""
    doc["features"] = doc["features"][:10]
    doc["region"] = {"slug": "town", "state": "NC", "bbox": BBOX, "utm_epsg": 32617}
    for f in doc["features"][:2]:
        f["properties"].update(usgs_mean_q_cfs=None, seasonal_cv=None,
                               flow_velocity_ms=0.5, velocity_feasibility=1.0)
    for name in ("flow_velocity_ms", "velocity_feasibility"):
        doc["provenance"]["parameters"][name] = {
            "kind": "real", "source": "s", "n_real": 9, "n_sites": 12,
            "fallback_reason": "old text"}
    doc["provenance"]["parameters"]["ej_index"].update(n_real=10, n_sites=10)
    return doc


def props(doc, name):
    return [f["properties"][name] for f in doc["features"]]


def test_default_velocity_becomes_null_and_stays_ranked(region):
    region["features"][2]["properties"]["flow_velocity_ms"] = 0.5        # measured
    assert rr.clear_default_velocity(region) == 2
    assert props(region, "flow_velocity_ms")[:3] == [None, None, 0.5]
    assert props(region, "velocity_feasibility")[:2] == [None, None]
    entry = region["provenance"]["parameters"]["flow_velocity_ms"]
    assert entry["n_fallback"] == 3 and "remains null" in entry["fallback_reason"]
    assert rr.rescore(region, 5) is True and len(region["features"]) == 10
    assert rr.clear_default_velocity(region) == 0


def test_all_default_region_reports_its_reason_as_a_fallback(region):
    region["provenance"]["parameters"]["flow_velocity_ms"] = {
        "kind": "fallback", "source": "s", "reason": "old", "n_real": 0, "n_sites": 10}
    rr.clear_default_velocity(region)
    entry = region["provenance"]["parameters"]["flow_velocity_ms"]
    assert "remains null" in entry["reason"] and "fallback_reason" not in entry


@pytest.fixture
def census(monkeypatch, region):
    """One block group around every site, except that site 0 sits alone in a block
    group with no residents; stored values follow the earlier ranking."""
    pts = rr.utm_points(region)
    for f in region["features"]:
        f["properties"]["catchment_area_km2"] = 0.01            # a 500 m disc
    alone = pts.iloc[0].buffer(600)
    cells = [alone, box(*pts.buffer(5000).total_bounds).difference(alone)]
    sites = [pts.iloc[i].distance(pts.iloc[0]) > 1200 for i in range(10)]
    region["features"] = [f for i, f in enumerate(region["features"]) if i == 0 or sites[i]]
    for f in region["features"]:
        f["properties"]["ej_index"] = 0.6
    region["features"][0]["properties"]["ej_index"] = 0.9

    def layer(bbox, utm, rank_empty=False):
        return gpd.GeoDataFrame({"demo_index": [0.9, 0.6] if rank_empty
                                 else [float("nan"), 0.7]}, geometry=cells, crs=utm)
    monkeypatch.setattr(rr.rg, "census_blockgroups_for_bbox", layer)
    return region


def test_ej_moves_to_the_new_ranking_once(census):
    n = len(census["features"])
    assert n > 2 and rr.recheck_ej(census) == n
    assert props(census, "ej_index") == [None] + [0.7] * (n - 1)
    entry = census["provenance"]["parameters"]["ej_index"]
    assert (entry["n_real"], entry["n_fallback"]) == (9, 1)
    assert "no residents" in entry["fallback_reason"]
    done = copy.deepcopy(census)
    assert rr.recheck_ej(census) == 0 and census == done


def test_ej_is_left_alone_unless_the_stored_values_reproduce(census, monkeypatch):
    census["features"][1]["properties"]["ej_index"] = 0.61
    before = copy.deepcopy(census)
    assert "do not match" in rr.recheck_ej(census) and census == before
    monkeypatch.setattr(rr.rg, "census_blockgroups_for_bbox", lambda *a, **k: None)
    assert "unavailable" in rr.recheck_ej(census) and census == before


def test_county_land_becomes_public_and_other_drift_does_not(region, monkeypatch):
    for f in region["features"]:
        f["properties"]["land_ownership"] = 0.5
    region["provenance"]["parameters"]["land_ownership"] = {
        "kind": "fallback", "source": "NC OneMap statewide parcels ownname",
        "reason": "r", "n_real": 0, "n_fallback": 12, "n_sites": 12}
    names = {rr.scored_point(f)[::-1]: o for f, o in zip(
        region["features"], ["WAKE COUNTY", "NCDOT", "TOWN OF CARY", "WAKE COUNTY FARM BUREAU"])}
    monkeypatch.setattr(rr.rs, "nc_parcel_owner_at", lambda lat, lon: names.get((lat, lon)))
    order = sorted(region["features"], key=rr.scored_point)
    hits = [order.index(f) for f in region["features"][:4]]
    monkeypatch.setattr(rr.rs, "points_on_parcels_like", lambda *a, **k: hits)
    assert rr.promote_owners(region) == 2
    assert props(region, "land_ownership")[:4] == [1.0, 1.0, 0.5, 0.5]
    entry = region["provenance"]["parameters"]["land_ownership"]
    assert (entry["kind"], entry["n_real"], entry["n_fallback"]) == ("real", 2, 10)
    hits = []
    assert rr.promote_owners(region) == 0
    monkeypatch.setattr(rr.rs, "points_on_parcels_like", lambda *a, **k: None)
    assert isinstance(rr.promote_owners(region), str)


def test_intakes_east_and_west_are_added_once(region, monkeypatch):
    near, west = (36.0, -78.9), (36.0, -79.64)          # west: past 0.5 degrees
    for f in region["features"][:3]:                    # at the western edge, 49 km away
        f["properties"].update(dem_lat=36.0, dem_lon=-79.096)
    sites = rr.utm_points(region)

    def score(points):
        layer = gpd.GeoDataFrame(geometry=[Point(lon, lat) for lat, lon in points],
                                 crs="EPSG:4326").to_crs(sites.crs)
        return [round(rr.impact.water_intake_score(pt, layer), 4) for pt in sites]
    assert rr.intakes_half_degree([near, west], BBOX) == [near]
    for f, v in zip(region["features"], score([near])):
        f["properties"]["water_intake_score"] = v
    monkeypatch.setattr(rr.rs, "nc_surface_intake_points", lambda bbox: [near, west])
    want = score([near, west])
    assert rr.recheck_intakes(region) == 3
    assert props(region, "water_intake_score") == want
    assert rr.recheck_intakes(region) == 0
    region["features"][0]["properties"]["water_intake_score"] += 1
    assert isinstance(rr.recheck_intakes(region), str)
    monkeypatch.setattr(rr.rs, "nc_surface_intake_points", lambda bbox: None)
    assert isinstance(rr.recheck_intakes(region), str)


def test_main_converts_an_older_file_then_settles(served, capsys):
    """Without any census, intake or parcel answer the velocity rule still applies,
    and the inputs that could not be checked are named."""
    path, index, _, _ = served
    doc = json.loads(path.read_text())
    for f in doc["features"][:5]:
        f["properties"].update(usgs_mean_q_cfs=None, flow_velocity_ms=0.5,
                               velocity_feasibility=1.0)
    path.write_text(json.dumps(doc))
    rr.main()
    out = capsys.readouterr().out
    assert "velocity 5" in out and "town: EJ: census data unavailable" in out
    now = json.loads(path.read_text())
    assert sum(v is None for v in props(now, "flow_velocity_ms")) == 5
    assert sorted(map(str, props(now, "ej_index"))) == sorted(map(str, props(doc, "ej_index")))
    files = path.read_bytes(), index.read_bytes()
    rr.main()
    assert (path.read_bytes(), index.read_bytes()) == files


def test_readme_sample_is_the_served_top_site(doc):
    """README section 8 shows the flagship's rank 1 record. Update it in the same
    change as the data."""
    with open(os.path.join(ROOT, "README.md")) as f:
        text = f.read().split("### Candidate site (GeoJSON Feature)", 1)[1]
    sample = json.loads(text.split("```json", 1)[1].split("```", 1)[0])
    top = min(doc["features"], key=lambda f: f["properties"]["rank"])
    assert sample["geometry"] == top["geometry"]
    assert sample["properties"] == {k: top["properties"][k] for k in sample["properties"]}
