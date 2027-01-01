# GRIME — Validation log

Receipt ledger for FIX_PLAN_2: every score-changing phase (1, 2, 3) re-runs the
paper's validation protocol and appends a row, so "did wiring real data change
the results?" is always answered with a number. Protocol constants are frozen in
`scripts/validate_paper.py`; per-run artifacts land in `cache/validation/`
(gitignored) with the run label in the filename.

## The published figures (SJWP paper, June 23 2026 USA submission)

| Figure | Value | Ground truth | Locally re-runnable? |
|---|---|---|---|
| Ellerbe recall (80 m) | **8/10 (80%)** | ECWA debris-hotspot log 2014–2025 (unpublished) | **No** — the 10 hotspot coordinates exist nowhere on this machine (searched repo, paper sources, vault, mail). Carried as published; misses would be invisible, so regression tracking rests on the other three columns. |
| Waterkeepers recall (80 m) | **22/27 (81.5%)** | Waterkeepers Carolina "Trash Trout" ArcGIS layer (public) | **Yes (reconstructed)** — layer re-fetched 2026-07-09 (29 features), frozen to the paper's 27 by excluding ObjectId 23 (Fort Mill — South Carolina; the paper set is NC-only) and ObjectId 29 (Raleigh–Walnut Creek — post-submission addition: highest ObjectId, no Install_Date, single Raleigh marker in the paper's Fig. 8). Fixture: `tests/fixtures/waterkeepers_trash_trout_locations.geojson`. |
| Dirichlet top-25 stability | **94.7%** (min 85, max 100, 9/10 sites >90%) | `mock_data/candidates.geojson` at tag `paper-2026` (147 live candidates) | **Yes (exact)** — reproduced 2026-07-10: mean 94.7, min 85.3, max 100.0, 9/10 >90% (`validate_paper.py --dirichlet`, n=10,000, seed 42, α=10×[.30,.25,.30,.15]). |

**Tag:** `paper-2026` → commit `591a4e0` (v2.2.2, June 22 2026) — the last commit
before submission; its `candidates.geojson` is byte-identical to the
version committed in `fd1ab99` (2026-06-18; MD5 `13db8a39fa39bd96f31d4e3da67a90f0`).

## Re-run protocol (what a row means)

The paper's statewide analysis predates `scripts/run_regions.py` and its exact
code was not preserved, so `scripts/validate_paper.py` reconstructs the paper's
documented protocol on the current pipeline (full rationale in the script
docstring):

- candidates at the **paper's density** (§2.2: 200 m spacing, >500-cell ≈
  0.05 km² accumulation threshold at 10 m), confined to mapped waterways (the
  shipped stream mask) — **not** the statewide runner's 1500 m / 2 km² config,
  which is a shortlist product, not the validation universe;
- one fixed ±0.03° bbox per trap, identical across phases;
- parameters wired by the **current** `wire_region_parameters` (the thing the
  fix phases change), scored by the shipped `compute_composite_score`,
  **default weights, no per-site calibration**;
- **recovered (PRIMARY)** = ≥1 post-hard-gate model candidate within **80 m**
  of the trap; this is not field confirmation of deployment feasibility.
  Distance is Euclidean in region UTM, a permissive stand-in for the paper's
  along-channel buffer. A secondary diagnostic count applies
  the paper's 0.70 threshold (composite ≥ 70 on the 0–100 scale) on top; that
  cutoff does not transfer to the pipeline's batch-relative MinMax composites
  (baseline shows in-buffer candidates at composite 40–60, never ≥70), so it
  is reported but not gated on. The primary metric was frozen from the phase-0
  baseline run alone, before any fix phase produced a number. Per-trap
  nearest/best diagnostics are stored in the run JSON so every miss is
  auditable.

Notes on comparability: with 200 m candidate spacing an 80 m buffer covers at
most ~80% of on-channel trap positions — the paper's own recall regime (80%,
81.5%) sits exactly at this geometric ceiling. Rows below compare like-for-like
(same harness, same bboxes); the paper row is the published anchor.

Stop rule (standing validation rule 4): if a step's Waterkeepers recall
drops below the reconstructed phase-0 baseline of **21/27**, STOP, report, do
not merge. Dirichlet mean must stay ≥ 94.7±0.5 and
top-10 rank shifts vs `paper-2026` are recorded every row.

## Log

| Phase | Params live | Ellerbe recall (80 m) | Waterkeepers recall (80 m) | Dirichlet top-25 % | Top-10 rank shifts vs paper |
|---|---|---|---|---|---|
| paper-2026 baseline (published) | 11/27 (committed Durham file) | 8/10 | 22/27 | 94.7% | — |
| phase-0 harness baseline (pre-change re-run, 2026-07-10) | 21/27 statewide (Durham file unchanged: 11/27) | n/a (not re-runnable) | **21/27** primary (0/27 at the ≥70 diagnostic — see protocol) | 94.7% (exact) | 0 (data untouched) |
| phase 1 — SEMS + PAD-US + SWAP wired (2026-07-10) | 24/27 statewide NC | n/a | **21/27** primary (= baseline; identical miss list — impact params feed scores, not gates) | 94.7% (committed file untouched) | 0 (data untouched until the regen) |
| phase 2 — parcels statewide + HR4 flood + velocity provenance (2026-07-10) | 26/27 statewide NC | n/a | **21/27** primary (= baseline; ownership never emits gate-tripping 0.0, flood feeds scores only) | 94.7% (committed file untouched) | 0 (regen pending) |
| phase 3 — USACE-NWN navigability gate (2026-07-10) | 26/27 statewide NC | n/a | **21/27** primary (= baseline) — gate ACTIVE with zero recall cost: removed 19–55 near-navigable candidates in 5 coastal trap areas (Washington, Kinston, 3× Wilmington), no inland site touched | 94.7% (committed file untouched) | 0 (regen pending) |
| regen — single fix-pass-2 regeneration (2026-07-10) | **24/27** flagship + regions (constants: truthful CSO zero, bank slope, litter) | n/a | 21/27 (unchanged — the harness generates its own candidates; code identical to phase 3) | **96.5%** on the re-scored flagship (min 82.8, max 100, 9/10 >90%); paper file at tag: 94.7% | Spearman ρ 0.893 over the same 147 sites; 8/10 of paper top-10 stay top-10, 9/10 top-25; largest shift rank 9→38 |
| fix3 step 1 — native-resolution NC lidar bank cross-sections (2026-07-12) | bank slope live in NC harness; committed flagship remains 24/27 until the one final regen | n/a | **21/27** primary (= baseline; 0/27 at ≥70 diagnostic; zero run failures) | 96.5% (committed flagship intentionally untouched) | 0 (flagship intentionally untouched until single regen) |
| fix3 step 2 — exact-category municipal litter complaints (2026-07-13) | Charlotte/Raleigh/Greensboro feeds live in harness; committed flagship remains 24/27 until the one final regen | n/a | **21/27** primary (= baseline; 0/27 at ≥70 diagnostic; zero run failures) | 96.5% (committed flagship intentionally untouched) | 0 (flagship intentionally untouched until single regen) |
| fix3 step 3 — national EPA/PAD-US coverage lift (2026-07-13) | current/open TRI/SEMS/ECHO inputs + state PAD-US/service fallback live; committed outputs remain untouched until one final regen | n/a | **21/27** primary (= baseline; 0/27 at ≥70 diagnostic; zero run failures) | 96.5% (committed flagship intentionally untouched) | 0 (flagship intentionally untouched until single regen) |
| fix3 step 4a — remove assumed OSM tourism fallback (2026-07-13) | a failed real OSM query is now an explicit constant 0.0 fallback, never an assumed 1.0 or per-site retry; committed outputs still await the single regen | n/a | **21/27** primary (= baseline; 0/27 at ≥70 diagnostic; zero run failures) | 96.5% (committed flagship intentionally untouched) | 0 (flagship intentionally untouched until single regen) |
| fix3 step 4b — honest zero-region + official 3DEP export fallback (2026-07-13) | zero-candidate mask receipts now write correctly; exhausted WMS retries use the filtered official 1/3-arc-second ImageServer at ~10 m, with cached provenance | n/a | **21/27** primary (= baseline; 0/27 at ≥70 diagnostic; zero run failures) | 96.5% (committed flagship intentionally untouched) | 0 (flagship intentionally untouched until single regen) |
| fix3 step 4c — complete-source failure semantics (2026-07-16) | failed OSM road and NBI queries are explicit fallbacks; successful empty NBI is a real zero; cross-state PAD-US never scores a partial inventory | n/a | **21/27** primary (= baseline; 0/27 at ≥70 diagnostic; zero run failures) | 96.5% (committed flagship intentionally untouched) | 0 (flagship intentionally untouched until single regen) |
| fix3 final — single all-region + flagship regeneration (2026-07-18) | **25/27** varying in the 147-site Durham flagship (truthful constants: CSO and unsupported litter complaints); **449/449** regional outputs, 9,903 sites, 13 honest zero-candidate regions | n/a | **21/27** primary (= hard-stop floor; 0/27 at ≥70 diagnostic; zero run failures) | **94.1%** (exact 94.112%; min 75.2, max 100.0, 9/10 >90%): 0.088 point below the 94.2 tolerance floor, recorded without tuning frozen scoring math or performing a second regeneration | vs `paper-2026`: Spearman ρ 0.895420; 7/10 paper top-10 remain top-10, 9/10 top-25; largest paper top-10 shift 9→42. vs previous live flagship at `4464f2e`: ρ 0.989807; 8/10 prior top-10 remain top-10, 10/10 top-25; largest prior top-10 shift 8→4 |

**Phase-0 baseline reading.** The reconstruction lands within ONE trap of the
published 22/27 despite a different candidate generator (Python pipeline at
paper density vs the June browser tool) — strong corroboration. The six misses
are auditable in `cache/validation/waterkeepers_recall_phase0-baseline.json`:
three geometric near-misses just past the buffer (Third Fork 97.5 m, South
Buffalo Trib 93.6 m — the 200 m-spacing coverage ceiling) and three small
urban tributaries the DEM/stream-mask pipeline doesn't carry a candidate onto
(Duffyfield Canal 194 m; Rankin St 630 m; McCumbers 586 m; Squash Branch
362 m) — the same miss mode the paper describes for its five misses. Rule-4
reference for phases 1–3: recall must stay ≥ 21/27 on this harness.

## Expansion run (2026-10-19)

Scoring code, weights, curves and gates unchanged; new regions only.
`scripts/build_expansion_config.py` added 164 NC census-designated places
(tier `cdp`) and the 400 most populous conterminous US places outside NC
(tier `city`) to `scripts/regions.json`; existing regions were byte-identical
before and after. The overnight batch finished 11 of them cleanly before a
multi-hour Overpass API outage (all public mirrors failing) stopped OSM fetches:

| Tier | Region | Sites | Params varying |
|---|---|---|---|
| cdp | Murraysville, NC | 16 | 21/27 |
| cdp | Piney Green, NC | 39 | 20/27 † |
| cdp | Anderson Creek, NC | 115 | 22/27 † |
| cdp | Lake Norman of Iredell, NC | 67 | 23/27 |
| cdp | Myrtle Grove, NC | 11 | 18/27 † |
| city | Phoenix, AZ | 77 | 21/27 † |
| city | Philadelphia, PA | 101 | 22/27 |
| city | San Antonio, TX | 153 | 20/27 |
| city | San Diego, CA | 159 | 21/27 † |
| city | Dallas, TX | 109 | 20/27 † |
| city | Lake Charles, LA | 72 | 21/27 |

† OSM leisure/tourism query failed during the run: `tourism_amenity_density`
is the documented constant fallback (stamped in each file's provenance).
Two more regions (Hampstead, Ogden) lost the OSM drive network and were
discarded rather than shipped. Totals now 460 regions, 10,822 sites.

Out-of-NC regions use the flood fallback, no parcel/litter/SWAP layer, and the
nearest listed estuary/beach reference (straight-line; near-constant within a
region, so it drops out of the ranking where far). Resume the remaining 553
configured regions with `python3 scripts/run_regions.py --supervise --tier cdp`
then `--tier city`; re-run a † region with `--force --only <slug>`.

## National expansion and scoring update (2026-12-27)

**Coverage.** 107 more US cities scored, for 567 regions and 21,651 sites: 449 in
North Carolina and 118 cities in 34 other states and Washington, DC. River names
and drawn streams are baked into every region file; baking changes display
fields only.

**Scoring update.** Weights, curves, thresholds and gates are unchanged.

- A missing value of an inverted parameter (`seasonal_cv`, `estuary_dist_km`,
  `beach_dist_km`) takes the highest value in its batch, so it earns no credit,
  as for every other missing input.
- Parcel owners match the public hints by whole words, and companies,
  associations and trusts stay unknown ownership (0.5).
- Fourteen NC border towns and Philadelphia read the facility inventories of
  every state they cover.
- Flagship `robustness_pct` is computed at n = 500, the same draws as
  `scripts/robustness_report.py`.

Served files were re-scored from their stored parameters with
`scripts/rescore_regions.py`:

| Measure | Result |
|---|---|
| Region files re-scored / unchanged | 357 / 210 |
| Parcel owners moved from public to unknown | 162 in regions, 4 in the flagship |
| Regions with a different top site | 58 |
| Top-10 overlap, regions with 20+ sites | mean 8.9 of 10, minimum 5 |
| Flagship top 10 | same sites, order and scores |
| Flagship Dirichlet top-25 stability | 94.1% (min 75.2, max 100.0, 9/10 >90%) |

Waterkeepers recall was not re-run: it counts candidates that pass the hard
gates, and none of these changes can add or remove one there. It stays at 21/27.

Resume the remaining 446 configured regions with
`python3 scripts/run_regions.py --supervise --tier city` then `--tier cdp`.

## Input rules for missing velocity, EJ, ownership and intakes (2027-01-01)

Weights, curves, thresholds and gates are unchanged. Four input rules:

- **Velocity.** A region site with no flow data has a null velocity. It passes the
  3.0 m/s gate, takes the lowest transport favorability in its batch and earns no
  installation credit. Flagship velocities are as before.
- **EJ index.** A block group with no residents (B03002 total 0) is left out of the
  percentile ranking and of the area weighting. A catchment holding only such block
  groups has no index. Population density is as before.
- **Ownership.** An owner whose whole name is one of the 100 NC counties is public,
  and so are NCDOT and "N C DEPT" names. PARK counts only as part of a public park or
  park agency name, so people named Park are unknown ownership. Private markers still
  win.
- **Intakes.** The surface-intake query reaches 50 km on every side of a region.

`scripts/rescore_regions.py` brings served files in line with these rules, including
files written by earlier code. It replaces the EJ index and the intake score only in a
file whose stored values it can first reproduce, and names every file where an input
was left as it was.

Effect on the 567 regions served before this change:

| Measure | Result |
|---|---|
| Region files changed | 447 of 567 |
| Sites with a changed input | velocity 6,010; EJ index 12,797; intake score 340; ownership 213 |
| Regions with a different top site | 93 |
| Top-10 overlap | mean 91.9%, minimum 2 of 10 (Henderson, NV) |
| Flagship | 128 EJ values change; top 10 keeps the same sites in the same order |
| Flagship Dirichlet top-25 stability | 94.1% (min 75.2, max 100.0, 9/10 >90%) |

When the flagship changes, copy its new rank 1 values into the sample record in README
section 8 (Candidate site). `tests/test_rescore.py` compares the two.
