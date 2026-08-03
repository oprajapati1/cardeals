# CLAUDE.md — cardeals

Nationwide used-EV deal scanner. Finds underpriced BMW i4, Tesla Model 3, and
Hyundai Ioniq 5/6 (plus a discovery pass over all used EVs), scored against a
hedonic price model, ranked by landed cost to Brookline MA, pushed via Telegram.

## Hard invariants — do not violate

- **Every source returns `Listing` from `store.py`. No exceptions.** A new
  adapter parses its API into `Listing` objects and registers in
  `sources.SOURCES`. Nothing downstream should know an API's raw shape.
- **Scoring uses robust z (median / MAD), never mean / stdev.** Underpriced
  cars are the target's left tail; a stdev scale lets them inflate it and hide
  themselves. See `score.py`. Keep it robust.
- **Sold listings stay in the table.** They are comps — `active=0`, never
  deleted. `store.comps()` and `all_comps()` intentionally include them.
- **Rank on landed cost, not sticker.** A cheaper far-away car loses to a
  closer one after transport + MA use tax + doc fees. `landed.py` is the ranking
  key for the shortlist; `deal_score` finds candidates, landed cost orders them.
- **Never add a scraper for a site that prohibits automated collection.**
  Facebook Marketplace, Cars.com, CarGurus, and Autotrader are **off limits** —
  no API and their terms forbid scraping. MarketCheck is the sanctioned source.

## Architecture

`sources.py` → `store.py` (SQLite, WAL) → `vin.py` (vPIC decode + recalls) →
`score.py` (hedonic + discovery) → `landed.py` (landed cost) → `run.py`
(orchestrator) → `alert.py` (Telegram). `models.py` holds EV domain facts
(warranty, charge port, ICCU). `mcp_server.py` optionally exposes the DB to
Claude Desktop (needs `mcp[cli]`, not a runtime dep).

## Live source status (verified 2026-07)

- **MarketCheck** — the ONLY live source. Base `api.marketcheck.com`.
  Plan = **500 calls/month, 5/sec** (1 search page = 1 call). This drives the
  once-daily cadence and the page caps in `run.py`. Do not add cadence without
  checking the quota math there.
- **Tesla inventory endpoint** — REMOVED. Returns 403 (Akamai). Model 3 comes
  from MarketCheck (8k+ used nationwide).
- **eBay** — REMOVED. Was a stub emitting empty make/model/year; needs OAuth we
  don't have.

## MarketCheck field gotchas (reconciled against live JSON)

- Real trim is **`build.version`** ("eDrive40", "Long Range"), NOT `build.trim`
  (coarse: "Base", "35"). The parser uses version.
- `inventory_type` is always "used" — NOT a title status. Title comes from
  `carfax_clean_title` (bool|null) + branded keywords in `heading`.
- `dealer.latitude/longitude` are **strings**; coerce to float.
- `price`/`miles` can be **null** — null-mileage candidates are unscoreable and
  are dropped in `score_model` (else they read as fake 0-mile bargains).
- Model casing varies (**"IONIQ 5"** vs our "Ioniq 5"). Store queries use
  `COLLATE NOCASE`; primary/discovery matching uppercases. Keep any new
  model-string comparison case-insensitive.

## VIN canonicalization (`vin.py`)

vPIC gives clean trims for BMW/Hyundai but **nothing for Tesla** — Tesla trim
falls back to the listing's `build.version`, normalized in `_normalize_trim`
(collapses "Dual Motor All-Whel Drive Long Range" → "Long Range"). If Tesla
trims start fragmenting the regression, that normalizer is where to look.

## EV domain facts (`models.py`, all cited in-file)

- Battery warranty: encode the **federal 8yr/100k floor that transfers** to used
  buyers, not Hyundai's original-owner 10/100k.
- Ioniq NACS/CCS + US build changeover: **MY2025**. Earlier = CCS + Korea.
- ICCU recalls: NHTSA campaigns **24V204000 / 24V868000** (2022-24 Ioniq 5,
  2023-25 Ioniq 6). `vin.open_recalls` surfaces them live.

## Targets (3 only)

BMW i4 (eDrive40 preferred via `trim_pref` rank bonus), Tesla Model 3, Hyundai
Ioniq 5. Ioniq 6 and discovery-mode were removed (owner only wants these three).
Each target has `collect_min_year` (comps) vs `report_min_year` (what's shown):
Ioniq 5 reports **2025+ only** (native NACS, no ICCU recall) but collects 2022+
as comps; a dedicated 2025+ pull in `collect()` guarantees those newer cars land
in the DB even though they're not the cheapest. `score_discovery` still exists in
score.py but is unused.

## Scoring passes

- **Primary** (`score_model`): cutoff **z ≤ -1.25**, peer-median fallback under
  `MIN_COMPS` (cold start only). All targets ranked together by `rank_score`
  (robust z + per-target secondary weights + eDrive40 trim bonus).
- **Secondary sort** (`RankWeights`): Ioniq weights low mileage / newer year over
  the last dollar of residual. Per-target in `run.py`, not hardcoded.
- `_quality_flags` "why is this cheap" gate: branded title, mileage far above
  norm, warranty exhausted, open battery recall, price implausibly low, private-
  seller-no-VIN, early-Leaf battery degradation.

## Carfax tiering (know the data)

MarketCheck exposes only `carfax_clean_title` and `carfax_1_owner` — NO accident
or service history (that's a paid per-VIN Carfax). Critically, **`carfax_clean_
title` is a sparse POSITIVE flag** (True ~8%); False/None means *unconfirmed*,
NOT branded. So don't gate on it. Tier 1 (`_is_clean_carfax`) = **single owner +
not branded** (carfax_1_owner is well-populated); a confirmed clean title shows
as a bonus ✓. `report.md` is tiered: "✅ single-owner, look here first" then
"⚠️ everything else". The digest surfaces only `_is_good_pick` (Tier 1 + no
beater flag). Stale listings (`deactivate_stale`, unseen > 4d) drop from
"available" but stay as comps.

## Year floor & daily digest

- Per-target `report_min_year` (i4/Model 3 = 2022, Ioniq 5 = 2025) filters what's
  shown; `collect_min_year` (2022) filters what's pulled for comps. MarketCheck
  `year_range` filters at the API so cheapest-first paging still reaches newer
  cars.
- The daily Telegram push is a **digest** (`build_digest`): standout deal + best
  single-owner pick per target model, plus the full tiered `report.md` as a
  document. Reads *current active* listings (not `reported`-gated) so it always
  reflects today's market. Notification sends are wrapped try/except — a Telegram
  timeout must never crash the scan and skip the CI DB commit.

## Dev

```bash
python3.12 -m venv .venv && ./.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
set -a && . ./.env && set +a                     # load MARKETCHECK_API_KEY etc.
./.venv/bin/python -m pytest tests/ -q            # fixtures + synthetic, no API calls
./.venv/bin/python -m cardeals.run --db deals.db --out report.md            # live run
./.venv/bin/python -m cardeals.run --db deals.db --out report.md --skip-fetch  # re-score only
```

Tests never hit the network: parser tests use recorded fixtures in
`tests/fixtures/`, score tests use synthetic populations. Keep it that way.

## Secrets

`.env` (gitignored) holds `MARKETCHECK_API_KEY`. Never commit it or paste the
key into a tracked file. CI uses repo secrets `MARKETCHECK_API_KEY`,
`TG_BOT_TOKEN`, `TG_CHAT_ID`.

## Scheduling

`.github/workflows/scan.yml` runs daily, checks out the orphan **`data`** branch
(holds `deals.db` + `report.md`), scans, commits the DB back. The data branch —
not the Actions cache — preserves comp history (cache evicts after 7 idle days).
