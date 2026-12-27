"""Region lookup in the explorer page, run in Node on the page's own source."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "dashboard" / "explore" / "index.html").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def between(start, end):
    i = PAGE.index(start)
    return PAGE[i:PAGE.index(end, i)]


def run_page(expression):
    """Load every configured region as scored, then evaluate `expression`."""
    regions = json.loads((ROOT / "scripts" / "regions.json").read_text())["regions"]
    index = [
        {k: r[k] for k in ("slug", "name", "state", "center", "bbox")}
        | {"status": "ok", "site_count": 5}
        for r in regions
    ]
    source = "\n".join([
        re.search(r"^let regionsIndex=null.*$", PAGE, re.M).group(0),
        between("const fold=", "// Reverse lookup"),
        between("function loadRegionsIndex()", "// Convert the baked"),
        "const API='',map=null,activeCityIdx=-1;",
        f"const INDEX={json.dumps(index)};",
        "const DOC={features:[{}],streams:null,provenance:{parameters:{impervious_pct:{kind:'fallback'}}}};",
        "globalThis.fetch=async u=>({ok:true,json:async()=>u.includes('/candidates')?DOC:{regions:INDEX}});",
        f"let places=JSON.parse(require('fs').readFileSync({json.dumps(str(ROOT / 'mock_data' / 'places.json'))}));",
        "for(const p of places)p._f=fold(p.n);",
        "const place=(n,pop)=>places.find(p=>p.c==='US'&&p.n===n&&(!pop||p.p===pop));",
        "const opens=p=>p.slug||(regionForPoint(p.lo,p.la,p._f)||{}).slug||null;",
        f"(async()=>{{await loadRegionsIndex();console.log(JSON.stringify(await({expression})))}})();",
    ])
    out = subprocess.run(["node", "-"], input=source, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


def test_cities_open_their_own_region():
    expected = {
        "Phoenix": "phoenix-az", "Las Vegas": "las-vegas-nv", "Chesapeake": "chesapeake-va",
        "Peoria": "peoria-az", "Apex": "apex", "Garner": "garner", "Newark": "newark-nj",
        "Queens": None,
    }
    # Largest place of each name; places.json is sorted by population.
    got = run_page(f"Object.fromEntries({json.dumps(list(expected))}.map(n=>[n,"
                   "opens(places.filter(p=>p.c==='US'&&p.n===n&&(n!=='Peoria'||p.lo<-100))[0])]))")
    assert got == expected


def test_twin_cities_open_different_regions():
    got = run_page("[475378,151306].map(n=>opens(place('Kansas City',n)))"
                   ".concat(places.filter(p=>p.n==='Kansas City'&&p.p===0).length)")
    assert got == ["kansas-city-mo", "kansas-city-ks", 0]


def test_unnamed_point_uses_nearest_containing_region():
    assert run_page("regionForPoint(-115.1372,36.175,'').slug") == "sunrise-manor-nv"


def test_region_document_keeps_its_provenance():
    got = run_page("fetchRegionCandidates('columbia')")
    assert got["provenance"]["parameters"]["impervious_pct"]["kind"] == "fallback"
