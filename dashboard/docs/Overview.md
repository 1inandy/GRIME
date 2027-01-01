## Inspiration

For us, the problem started close to home. Ellerbe Creek runs through Durham, North Carolina, on its way to Falls Lake, which supplies drinking water for much of the Triangle. After storms, we watched what the city washed into it: bottles, bags, and wrappers snagged on roots and piled against culverts, with more carried downstream before anyone could reach it.

Then, visiting relatives in India and China, we saw the same problem at a far larger scale. Rivers that whole communities depend on, where families still wash clothes, were choked with plastic, and the current carried it through town and downstream as far as we could see. The people living there weren't ignoring it, but they couldn't fix it either. The rivers were too wide to block entirely, the currents too strong for makeshift barriers, and no one could tell them where intervention would actually make a difference. Where nets had been tried, some tore in the current while others sat in the wrong spots entirely.

From a Durham creek to rivers in India and China, the scale changed but the problem didn't, and the data shows how far it reaches: over 1,000 rivers worldwide carry roughly 80% of ocean-bound riverine plastic — Meijer et al. (2021) attribute the 80% cumulative figure to 1,656 rivers — most of them too irregular for conventional netting. The question then became:

> **If we can't net every river, and the nets you do place keep failing, how do you decide where your limited resources will capture the most plastic?**

Today, we introduce GRIME: A solution to that very question. Not bigger nets or more nets, but the right ones in the right places. GRIME extends the methodology of the WaterGate model (Anand, Cheng, Rose, 2023)[^1], which scored flood-prone locations on three parameters: catchment area, runoff coefficient, and discharge. GRIME redirects that hydrological framework toward trash accumulation prediction and expands it from 3 to 27 parameters across 6 families, adding feasibility constraints, environmental justice weighting, and a two-level scoring architecture.

[^1]: N. Anand, G. Cheng, T. Rose, "WaterGate: An Accessible Computational Analysis of Flooding Patterns," 2023. https://github.com/navvye/WaterGate

## What it does

GRIME is a multi-parameter optimization engine that identifies the best locations to deploy trash interception nets in waterways, anywhere on Earth. Rather than guessing where to put nets or relying on expensive manual surveys, GRIME evaluates every candidate site using 27 geospatial parameters organized into 6 parameter families, which aggregate into 4 interpretable sub-scores:

* **Generation**: Is trash entering here?
* **Flow**: How does water move it?
* **Impact**: What will happen downstream?
* **Feasibility**: Can we even install a net?

These combine into a single composite score from 0 to 100 via a two-level weighted architecture (detailed in the scoring section below). Sites where deployment is physically impossible, because of channels too wide to span or currents too fast for anchoring, are eliminated by hard gates before scoring begins. North Carolina sites are also screened against navigable shipping channels; sites in other states are not yet screened. Land ownership is a soft score: public land scores 1.0, and private or unknown land scores 0.5 and stays in the ranking. The model also explicitly weights environmental justice through a demographic index reconstructed from live Census ACS data (EPA decommissioned EJSCREEN in 2025), prioritizing sites that serve overburdened communities.

The system works in two modes. The **research pipeline** ingests real 10m elevation data from USGS 3DEP, runs a full computational hydrology pipeline to extract stream networks, then scores every candidate point using live data from federal APIs where available (USGS, EPA, Census; anything unfetchable falls back to documented constants that the per-run provenance block reports). The **interactive dashboard** lets anyone click on any of 89,518 places across 239 countries and territories, fetches real waterway geometry from OpenStreetMap, generates and scores net placements client-side, and renders color-coded results on a Mapbox map in under 5 seconds.

The output is a ranked list of deployment sites with sub-score breakdowns and parameter evidence for each one.

## How we built it

### Hydrological Pipeline

We built a DEM-based hydrology engine using `pysheds` that takes raw 10m elevation data from USGS 3DEP and produces a complete stream network. The pipeline fills pits, resolves depressions and flats, computes D8 flow direction, runs flow accumulation, and extracts stream geometries at a configurable threshold (500 cells = 0.05 km²). Candidate net sites are then generated every 200m along extracted streams. The served datasets use a coarser setting: streams draining at least 2 km² (20,000 cells), with candidates every 1,500m.

### Parameter Computation

Each candidate is evaluated on 27 parameters *designed* to pull from federal and state sources (USGS NWIS/3DEP/NHDPlus, EPA TRI/ECHO/SEMS, Census ACS, USGS PAD-US, NC OneMap). Coverage is honest and recorded per run: the frozen June 2026 Durham run had **11 of 27 parameters varying live** (EPA ECHO and USGS StreamStats were down; PAD-US/NBI/SEMS were not yet wired), the fix-pass-2 regeneration reached **24 of 27**, and the final Fix 3 regeneration (July 2026) produced 147 Durham sites with **25 of 27 parameters varying**. The two constants are truthful CSO zero and the documented unsupported municipal-litter fallback; Fix 3 also completed all 449 configured regional outputs with 9,903 sites (current coverage is listed by `/api/regions`). The scoring engine drops constant columns and renormalizes the surviving weights; every output geojson's `provenance` block and `/api/weights` record the actual live/fallback split for that run. The environmental-justice index is reconstructed from Census ACS demographics because EPA decommissioned EJSCREEN in 2025. Flow velocity is estimated using Manning's equation applied to DEM-derived slope and channel geometry:

**V = (1/n) · R²ᐟ³ · S¹ᐟ²**

where *n* is Manning's roughness coefficient (selected by channel type, ranging from 0.015 for concrete-lined urban channels to 0.070 for sluggish weedy ones), *R* is the hydraulic radius in meters, and *S* is the channel slope. The hydraulic radius is approximated assuming a rectangular channel:

**R = (W × D) / (W + 2D)**

where *W* is channel width and *D ≈ 0.3W* (bankfull approximation). A continuity estimate (gauge discharge area-scaled to the candidate's catchment, divided by the cross-section) is blended in, and the final velocity estimate is the geometric mean:

**V_final = √(V_Manning · V_continuity)**

This hedges against errors in either the DEM slope (which can be noisy at 10m resolution) or the rectangular channel assumption. Proximity-based parameters use a Cauchy kernel for inverse-distance scoring:

**score = Σ 1 / (1 + (dᵢ / h)²)**

where *dᵢ* is the distance to source *i* and *h* is the half-decay distance (500m default). Drinking water intake proximity uses an exponential decay instead: score = Σ exp(−dᵢ / 10), giving intakes within 5km a weight of ≈ 0.61 and those within 1km a weight of ≈ 0.90.

### Scoring Architecture

We designed a two-level weighted scoring system: 27 parameters aggregate into 4 interpretable sub-scores, which combine via a second weight layer into the composite. This structure has a specific advantage. A city planner can look at a candidate and immediately see "high generation, low feasibility" without needing to parse 27 individual numbers.

To test whether top-ranked sites are robust to our specific weight choices, the system performs Monte Carlo sensitivity analysis. The runtime `robustness_pct` field is a strict per-site top-5 membership metric. The paper-validation receipt is broader: `scripts/validate_paper.py --dirichlet` measures whether the baseline top 10 stay inside the top 25 across 10,000 seeded draws. Both sample perturbed weight vectors from a Dirichlet distribution:

**ω' ~ Dir(α), where α = 10 × [0.30, 0.25, 0.30, 0.15]**

The scaling factor of 10 controls perturbation magnitude, concentrating samples near the baseline weights. For each runtime perturbation, composite scores are recomputed and the top 5 sites are recorded. This stricter per-site number should not be compared directly to the top-25 paper-validation percentage.

### Dashboard

The frontend is a single `index.html` file using Mapbox GL JS with a 6MB places database. Clicking any city fires an Overpass API query for real waterway geometry, runs a three-phase placement algorithm entirely client-side (constraint satisfaction, full scoring, then population-scaled risk-percentile filtering), and renders results in under 5 seconds.

### Tech Stack

| Component | Technology |
|---|---|
| Core language | Python |
| Hydrology | pysheds, py3dep |
| Geospatial | GeoPandas, Shapely, rasterio |
| Math | NumPy |
| API server | FastAPI, uvicorn |
| Frontend map | Mapbox GL JS |
| Waterway data | OpenStreetMap Overpass API |
| Federal data | USGS, EPA, Census (free; Census ACS needs a free key — see `.env.example`) |

## Challenges we ran into

**pysheds on Windows.** The DEM hydrology pipeline depends on `pysheds`, `rasterio`, and `fiona`, all of which have C dependencies that frequently fail to compile on Windows. We solved it by building the dashboard as a fully independent client-side system that bypasses `pysheds` entirely, using OSM waterway data and client-side scoring instead.

**Thin ground truth.** There is no public dataset of correct trash net placements, so every weight in the model comes from literature and informed heuristics, not optimization. Instead, we tested the rankings against the closest real records we could find (see Accomplishments below) and stress-tested the weights with a Dirichlet sensitivity analysis: across 10,000 random weight draws, Durham's top-10 sites stay in the top 25 in 94.1% of draws on average.

**OSM data coverage is uneven.** OpenStreetMap has excellent waterway data in the US and Europe but highly variable coverage in developing nations, exactly the places that need trash interception most.

**Channel width estimation.** Fewer than 5% of OSM waterways have width tags. The browser explorer uses the tag where one exists and estimates width from waterway type elsewhere; the served datasets use the Bieger et al. 2015 regional width curve on DEM drainage area, and a direct `score_candidates.py --live` run uses a mapped width or nearby bridge span where available and a stream-order estimate elsewhere.

**API rate limits and timeouts.** The Python pipeline makes sequential calls to several federal APIs per candidate site. Every external call is wrapped in a `safe_call()` function with sensible defaults so the pipeline runs end-to-end reliably.

## Accomplishments that we're proud of

**Checked against real trap sites.** Waterkeepers Carolina publishes where its member groups have installed trash traps across North Carolina. In a reproducible statewide re-run, GRIME places a candidate within 80 m of 21 of those 27 sites (our June 2026 paper reported 22). That is measured on dense validation candidates every 200 m, not the sparser shortlist on the map. On Ellerbe Creek, the paper's shortlist came within 80 m of 8 of the 10 recurring debris hotspots the local watershed association has logged since 2014. Receipts for every figure are in `VALIDATION_LOG.md`.

**Global coverage, not a single demo.** The dashboard works for 89,518 places in 239 countries and territories. Click Lagos, click Jakarta, click Durham: it fetches real waterway data and scores candidate sites in seconds.

**Reproducible by design.** Every data source we use is free (Census ACS needs a free, instant API key; the rest are keyless). The offline demo dataset regenerates deterministically with zero network; the live scored datasets are shipped as frozen artifacts because re-running them needs the network-bound pipeline, a Census key, and the one-time bulk downloads recorded in `cache/*/PROVENANCE.txt`.

**Interpretable by design.** We deliberately chose a two-level scoring architecture over a black-box model, because the people who would actually deploy nets need to understand and trust the recommendations, not just receive a number.

**Blended flow velocity.** Manning's equation on real DEM-derived slopes, blended (geometric mean) with an area-scaled continuity estimate from USGS gauge discharge. The two share the cross-section geometry, giving a soft blend of the two estimates.

**Environmental justice as a first-class parameter.** The model explicitly weights whether a candidate site serves an overburdened community, using an environmental-justice index reconstructed from Census ACS demographics (EPA decommissioned EJSCREEN in 2025) that most trash interception projects ignore entirely.

## What we learned

**Computational hydrology is deep.** What sounds simple, finding the streams on a map, requires pit-filling, depression-filling, flat resolution, D8 flow direction, and accumulation thresholding before you even get a stream network. Each step has failure modes that cascade downstream.

**Interpretability matters more than complexity.** The two-level architecture is less powerful than a learned model but far more useful when your end user is a city planner, not a data scientist.

**Free public data is powerful.** Federal APIs like EPA ECHO and USGS NWIS are incredible resources, and building robust integrations around them was as much work as the core scoring logic.

**The hardest part of site selection is feasibility, not desirability.** It's easy to find places with lots of trash. It's hard to find places where you can actually install and maintain a net, with road access, manageable current velocity, public land, and a channel narrow enough to span.

## What's next for GRIME (Garbage River Interception & Modeling Engine)

**Precision, not just recall.** Both validations ask whether GRIME re-finds places where traps already are. Next is a blinded review: two people rate top-, middle- and bottom-ranked candidates in Durham and Raleigh without seeing the scores, then we field-check a random sample and report how many high-scoring empty sites would really work.

**A monitored pilot.** One city or watershed group installs a trap at a site from a GRIME shortlist and logs cleanouts and bypass. That gives us our first numbers in kilograms and lets us calibrate the 0.65 capture efficiency the occlusion model assumes today.

**More places, more users.** Validate the model outside North Carolina, starting where siting decisions are already required (California's Trash Amendments give permittees until December 2030), and work with municipal stormwater teams on how GRIME's shortlists fit the way they actually choose sites. As ground truth grows, refine the weights with the Bayesian optimization scaffold already in `core/scoring.py`.

**Real-time discharge integration.** Connect to USGS real-time gauge feeds so the model adjusts scores dynamically as storm events shift conditions.

**Storm-aware scoring.** Most river plastic moves in storm pulses, and today's scores are static. Public cleanout records let us test storm-weighted scoring, and seasonal variation would tell crews _when_ to deploy, not just _where_.

**Multi-city normalized scoring.** Build a global normalization framework so organizations can compare sites across cities and countries.

**Cost modeling.** Add deployment cost and maintenance estimates so the output becomes a full cost-benefit analysis:

**max Σ Sᵢ · Pᵢ, subject to Σ Cᵢ ≤ B**

where *Sᵢ* is the site selection indicator, *Pᵢ* is estimated annual plastic throughput at site *i*, *Cᵢ* is deployment cost, and *B* is total budget.
