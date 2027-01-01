"""The explorer page's own script, run in Node with a stubbed DOM, map and network."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "dashboard" / "explore" / "index.html").read_text(encoding="utf-8")
SCRIPT = re.findall(r"<script>(.*?)</script>", PAGE, re.S)[-1]
REGIONS = ROOT / "mock_data" / "regions"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

# No Mapbox token is served, so the page's own init() stops before the map; the
# harness then installs a map stub and loads the data the way init() does.
STUBS = """
const els={};
const el=()=>({innerHTML:'',textContent:'',value:'',style:{},attrs:{},clientHeight:0,
  classList:{add(){},remove(){},toggle(){},contains:()=>false},addEventListener(){},appendChild(){},
  setAttribute(k,v){this.attrs[k]=v},focus(){focused=this},closest:()=>null});
let focused=null;
globalThis.document={body:el(),activeElement:null,createElement:()=>el(),addEventListener(){},
  getElementById:id=>els[id]||(els[id]=el()),querySelector:()=>null};
globalThis.location={hostname:'test',origin:''};
globalThis.innerWidth=1400;
globalThis.requestAnimationFrame=f=>f();
globalThis.mapboxgl={LngLatBounds:class{extend(){}isEmpty(){return true}}};
console.log=console.warn=()=>{};
const fs=require('fs'),calls=[];
let failing=null;
globalThis.fetch=async(u,opts)=>{
  calls.push(u);
  if(failing&&failing.test(u))return{ok:false,status:503};
  if(/api.regions$/.test(u))return{ok:true,json:async()=>({regions:INDEX})};
  const m=u.match(/regions\\/([^/]+)\\/candidates$/);
  if(m)return{ok:true,json:async()=>JSON.parse(fs.readFileSync(REGION_DIR+'/'+m[1]+'.geojson'))};
  if(/interpreter$/.test(u))return{ok:true,json:async()=>({elements:OSM})};
  return{ok:false,status:404};
};
let OSM=[];
"""
SETUP = """
map=new Proxy({},{get:(_,k)=>k==='getSource'||k==='getLayer'?()=>undefined:()=>{}});
const text=id=>els[id].innerHTML.replace(/<[^>]*>/g,' ').replace(/\\s+/g,' ').trim();
const load=async()=>{
  places=JSON.parse(fs.readFileSync(PLACES_FILE));
  for(const p of places){p._f=fold(p.n);p._k=searchKey(p._f)}
  indexCountries();
  await loadRegionsIndex();
};
const place=(n,pop)=>places.find(p=>p.c==='US'&&p.n===n&&(!pop||p.p===pop));
const opens=p=>(regionForPlace(p)||{}).slug||null;
const found=q=>{
  renderPlaceList(q);
  return[...els['place-list'].innerHTML.matchAll(/openCity\\((\\d+)\\)/g)].map(m=>places[m[1]]);
};
const top=q=>{const p=found(q)[0];return p?[p.n,(regionForPlace(p)||{}).state||null]:null};
const open=async(n,cc='US')=>{await openCity(places.findIndex(p=>p.n===n&&p.c===cc))};
const chip=l=>{const m=els['site-detail'].innerHTML.match(new RegExp('pchip-l">'+l+' (.*?)</div><div class="pchip-v">(.*?)</div>'));
  return m&&[m[1].replace(/<[^>]*>/g,''),m[2]]};
"""


def run_page(body, live=False):
    """Evaluate `body` (an async function body) with every configured region scored,
    or with the shipped index when `live`."""
    if live:
        index = json.loads((REGIONS / "index.json").read_text())["regions"]
    else:
        regions = json.loads((ROOT / "scripts" / "regions.json").read_text())["regions"]
        index = [
            {k: r[k] for k in ("slug", "name", "state", "center", "bbox")}
            | {"status": "ok", "site_count": 5}
            for r in regions
        ]
    source = "\n".join([
        "const print=console.log;", STUBS,
        f"const INDEX={json.dumps(index)},REGION_DIR={json.dumps(str(REGIONS))};",
        f"const PLACES_FILE={json.dumps(str(ROOT / 'mock_data' / 'places.json'))};",
        SCRIPT, SETUP,
        f"(async()=>{{await load();const out=await(async()=>{{{body}}})();"
        "print(JSON.stringify(out));process.exit(0)})()"
        ".catch(e=>{console.error(e);process.exit(1)});",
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
    got = run_page(f"return Object.fromEntries({json.dumps(list(expected))}.map(n=>[n,"
                   "opens(places.filter(p=>p.c==='US'&&p.n===n&&(n!=='Peoria'||p.lo<-100))[0])]))")
    assert got == expected


def test_twin_cities_open_different_regions():
    got = run_page("return [475378,151306].map(n=>opens(place('Kansas City',n)))"
                   ".concat(places.filter(p=>p.n==='Kansas City'&&p.p===0).length)")
    assert got == ["kansas-city-mo", "kansas-city-ks", 0]


def test_unnamed_point_uses_nearest_containing_region():
    assert run_page("return regionForPoint(-115.1372,36.175,'').slug") == "sunrise-manor-nv"


def test_region_document_keeps_its_provenance():
    got = run_page("return (await fetchRegionCandidates('anaheim-ca')).provenance")
    assert got["parameters"]["navigable_dist_m"]["kind"] == "fallback"


def test_places_outside_the_us_never_open_a_region():
    got = run_page("""
      const inBox=places.filter(p=>p.c!=='US'&&regionForPoint(p.lo,p.la,p._f));
      await open('Windsor','CA');
      return {names:inBox.map(p=>p.n),opened:inBox.filter(opens).length,
              slug:activeRegionSlug,askedOsm:calls.some(u=>/interpreter/.test(u))}""", live=True)
    assert {"Windsor", "Nuevo Laredo", "Fort Erie"} <= set(got["names"])
    assert (got["opened"], got["slug"], got["askedOsm"]) == (0, None, True)


def test_city_and_state_search_prefers_that_state():
    cities = ["Portland, ME", "Aurora, IL", "Wilmington, DE", "Rochester, MN", "Greenville, SC",
              "Burlington, VT", "Peoria, IL"]
    wrong = ["OR", "CO", "NC", "NY", "NC", "NC", "AZ"]
    got = run_page(f"return {json.dumps(cities)}.map(top)", live=True)
    assert [g[0] for g in got] == [c.split(",")[0] for c in cities]
    assert all(g[1] != w for g, w in zip(got, wrong)), got
    # A box that crosses the state line lowers the rank without hiding the city.
    assert run_page("return top('East Saint Louis, IL')", live=True)[0] == "East Saint Louis"


def test_state_search_lists_its_scored_cities():
    got = run_page("""return Object.fromEntries(['California','Arizona','Nevada','Ohio','Texas']
      .map(s=>[s,found(s).filter(p=>(p.st||p.rs)===STATE_BY_NAME[s.toLowerCase()]).length]))""", live=True)
    assert all(n >= 4 for n in got.values()), got


@pytest.mark.parametrize("query, city", [
    ("Winston Salem", "Winston-Salem"), ("St Paul", "Saint Paul"), ("Ft Worth", "Fort Worth"),
    ("Saint Louis", "St. Louis"), ("St. Lou", "St. Louis"), ("Washington DC", "Washington"),
    ("Charlotte NC", "Charlotte"), ("Charlotte North Carolina", "Charlotte"),
    ("Charlotte", "Charlotte"), ("Mumbai, India", "Mumbai"),
])
def test_common_spellings_find_the_city(query, city):
    assert run_page(f"return top({json.dumps(query)})", live=True)[0] == city


@pytest.mark.parametrize("query, country", [
    ("St. Petersburg", "US"), ("Saint Petersburg", "RU"), ("Saint-Louis", "SN"), ("Saint-Paul", "RE"),
])
def test_exact_spelling_ranks_above_a_looser_match(query, country):
    got = run_page(f"const p=found({json.dumps(query)})[0];return [p.n,p.c]", live=True)
    assert got == [query, country]


def test_unmatched_search_lists_nothing():
    assert run_page("return found('zzqqxx').length") == 0


def test_region_chips_name_the_source_of_each_value():
    got = run_page("""
      await open('Anaheim');
      const tags=i=>{selectCand(i);return Object.fromEntries(
        ['Velocity','Mean Q','Imperv','Pop','Waterway','Site type'].map(l=>[l,chip(l)]))};
      return [tags(activeCandidates.findIndex(c=>c.mq==='—')),tags(activeCandidates.findIndex(c=>c.mq!=='—'))]""", live=True)
    missing, measured = got
    assert missing["Velocity"] == ["", "\u2014 m/s"]
    assert missing["Mean Q"][0] == missing["Imperv"][0] == ""
    assert missing["Pop"][0] == "LIVE"
    assert missing["Waterway"] is None and missing["Site type"] is None
    assert measured["Velocity"][0] == measured["Mean Q"][0] == "LIVE"


def test_region_panel_reports_the_pipeline_counts():
    got = run_page("""
      await open('Leland');const leland=text('city-view'),info=els.info.textContent;
      await open('Anaheim');return [leland,info,text('city-view')]""", live=True)
    assert "62 scored sites · 14 removed by the waterway mask · 5 by hard gates" in got[0]
    assert not re.search(r"catch rate|occlusion|evaluated", got[0])
    assert "top" not in got[1]
    assert "Navigability not screened" not in got[0]
    assert "Navigability not screened in this region" in got[2]


def test_site_away_from_its_named_river_is_labelled_near_it():
    got = run_page("""
      const f=snap=>({geometry:{coordinates:[0,0]},properties:{river_name:'Jacobs Creek',snap_dist_m:snap}});
      return [f(12),f(0),f(null)].map(regionFeatureToCandidate).map(c=>[c.stream,c.riverKey])""")
    assert got == [["Jacobs Creek", "jacobs creek"], ["Jacobs Creek", "jacobs creek"],
                   ["Unnamed creek near Jacobs Creek", "__region_2"]]


def test_unnamed_sites_are_not_counted_as_rivers():
    got = run_page("await open('East Bend');return els.info.textContent", live=True)
    assert got.startswith("East Bend · ") and "surface rivers" not in got


def test_failed_region_download_offers_retry_and_no_estimates():
    got = run_page("""
      failing=/regions\\/charlotte/;
      await open('Charlotte');
      const first=[text('city-view'),initialFetchInFlight,calls.some(u=>/interpreter/.test(u))];
      failing=null;
      retryCity();
      while(!activeCandidates.length)await new Promise(r=>setTimeout(r,5));
      return [...first,activeRegionSlug]""", live=True)
    assert "Scored data for this city could not be loaded" in got[0]
    assert got[1:] == [True, False, "charlotte"]


def test_leaving_river_focus_keeps_the_site_and_keyboard_focus():
    got = run_page("""
      await open('Durham');
      const rows={};
      document.querySelector=q=>{const m=q.match(/data-i="(\\d+)"/);return m&&(rows[m[1]]||(rows[m[1]]=el()))};
      const status=()=>els['site-status'].textContent.split('. ').pop();
      const i=activeCandidates.findIndex(c=>c.stream);
      const river=()=>enterRiverFocus('__unnamed_1','River');
      const out=[];
      selectCand(i);out.push(status());
      await river();out.push(status());
      document.activeElement={closest:()=>true};
      exitRiverFocus();
      out.push(status(),selectedCand===i,focused===rows[i]);
      clearSelectedCand();
      await river();focused=null;exitRiverFocus();
      out.push(focused===els['back-btn']);
      document.activeElement={closest:()=>null};
      await river();focused=null;exitRiverFocus();
      out.push(focused===null);
      return out""", live=True)
    assert got == ["Press Escape to close.", "Press Escape to return to the city view.",
                   "Press Escape to close.", True, True, True, True]


def _contrast(a, b):
    def luminance(colour):
        h = colour.lstrip("#")
        h = h if len(h) == 6 else "".join(c * 2 for c in h)
        rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("rule", [r":root \{", r"body\.theme-light \{ --bg"])
def test_accent_buttons_have_readable_labels(rule):
    line = re.search(rule + r".*", PAGE).group(0)
    acc, label = (re.search(rf"--{n}:\s*(#\w+)", line).group(1) for n in ("acc", "on-acc"))
    assert _contrast(acc, label) >= 4.5
    assert len(re.findall(r"background:var\(--acc\);color:var\(--on-acc\)", PAGE)) == 3


def test_missing_place_list_is_a_visible_error():
    got = run_page("""
      failing=/places.json/;
      initMap=async()=>true;
      let shown=null;
      showFatalError=(...a)=>{shown=a};
      await init();
      return shown""")
    assert got[0] == "Place list unavailable" and got[2] is True


def test_estimate_percentage_matches_the_selection():
    got = run_page("""
      const s={osmId:1,name:'A',baseName:'A',order:2,estWidth:3,waterway:'stream',underground:false,
        coords:Array.from({length:40},(_,i)=>[0,i*0.0015])};
      activeCandidates=generateCandidates([s],3e6,'US',1);
      updateCityInfo('Test');
      return [pipelineStats.scored,pipelineStats.deployed,els.info.textContent]""")
    scored, deployed, info = got
    assert deployed == 5 and deployed < scored
    assert f"top {round(100 * deployed / scored)}%" in info


def test_unnamed_culvert_with_a_site_is_drawn_as_site_bearing():
    got = run_page("""
      const data={elements:[{id:3,tags:{waterway:'stream',tunnel:'culvert'},
        geometry:[{lon:0,lat:0},{lon:0,lat:0.01}]}]};
      activeCandidates=generateCandidates(parseStreams(data),1000,'US',1);
      drawStreams=parseStreamsFull(data);
      return [activeCandidates.length,buildStreamLayerGeo().features[0].properties.hasSite]""")
    assert got == [2, 1]
