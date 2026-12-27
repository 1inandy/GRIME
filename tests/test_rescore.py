"""scripts/rescore_regions.py re-scores served files from stored parameters."""
import copy
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import rescore_regions as rr                                    # noqa: E402

FLAGSHIP = os.path.join(ROOT, "mock_data", "candidates.geojson")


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
    monkeypatch.setattr(sys, "argv", ["rescore", "--only", "town"])
    hook = {"on_lookup": lambda: None}

    def owner(lat, lon):
        hook["on_lookup"]()
        return "STILL SUSAN M" if (lat, lon) == (vlat, vlon) else "MONTGOMERY COUNTY"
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
