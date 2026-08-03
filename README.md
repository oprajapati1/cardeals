# cardeals

Daily scanner for underpriced used EVs, scored against a hedonic price model and
ranked by **landed cost** to Brookline, MA. Targets: **BMW i4** (eDrive40
preferred), **Tesla Model 3**, **Hyundai Ioniq 5** (2025+ only — native NACS
port, no ICCU recall). Results are tiered by Carfax signal (single-owner first).

## Setup

```bash
python3.12 -m venv .venv
./.venv/bin/pip install -r requirements.txt          # requests, numpy
cp .env.example .env                                 # then put your key in .env
# .env:  MARKETCHECK_API_KEY=...     (gitignored, never commit it)

set -a && . ./.env && set +a
./.venv/bin/python -m cardeals.run --db deals.db --out report.md
```

First runs report little of value — the regression needs comps. Run it daily
for two to three weeks before trusting a score. Re-score without hitting the
API:

```bash
./.venv/bin/python -m cardeals.run --db deals.db --out report.md --skip-fetch
```

## How scoring works

1. Every pull writes into SQLite. Sold listings stay in the table — they still
   carry pricing signal.
2. Per (make, model), fit `log(price) ~ age + log(mileage) + trim + region`.
3. Standardize residuals with **median and MAD**, not mean/stdev — underpriced
   cars are the left tail you're hunting, and stdev would let them hide.
4. Rank by residual z. Primary targets report below **z = -1.25**; discovery
   requires **z = -2.5** and a minimum group size (no peer-median fallback).
5. Re-rank the shortlist by **landed cost** (transport + MA 6.25% use tax + doc
   + title/reg), because a cheaper far-away car can lose to a closer one.

Cars are enriched from the VIN (NHTSA vPIC) for a clean canonical trim, and
Ioniq listings get open ICCU recall campaigns, charge-port (NACS vs CCS), and
remaining federal battery-warranty months attached.

## Sources

| Source | Status | Notes |
|---|---|---|
| MarketCheck | **live** | The workhorse. Base `api.marketcheck.com`. Plan = 500 calls/month. |
| Tesla used inventory | **removed** | Endpoint now 403s. Model 3 covered by MarketCheck (8k+ used). |
| eBay Browse | **removed** | Was a stub polluting comps; needs OAuth we don't have. |
| Cars.com / CarGurus / Autotrader / FB Marketplace | **never** | No API and their terms prohibit scraping. Off limits. |

### Quota

The MarketCheck plan allows **500 calls/month** (1 search page = 1 call). That
caps the design at roughly one scan per day; the "every 15 minutes" cadence some
earlier notes mention is not possible on this plan. Page budgets live in
`cardeals/run.py` (~15 calls/run ≈ 450/month). Bump them only on a bigger plan.

## Alerting (Telegram)

Set `TG_BOT_TOKEN` and `TG_CHAT_ID` (create the bot via @BotFather). Each run
pushes a **daily digest**: the standout deal and the best single-owner pick for
each target model (i4 / Model 3 / Ioniq 5), followed by the full tiered
`report.md` as an attachment. The digest reflects the current market each day
(not just brand-new listings); listings first seen in the last 36h are tagged 🆕.
Without the tokens the code no-ops and just writes `report.md`.

**Carfax:** MarketCheck exposes only clean-title and single-owner flags (no
accident history — that's a paid per-VIN Carfax you run on your shortlist).
`carfax_clean_title` is a sparse positive flag, so the report tiers on
**single-owner + not-branded** ("look here first"), with a confirmed clean title
shown as ✓. Sold/pulled listings are dropped after 4 days unseen.

## Scheduling

`.github/workflows/scan.yml` runs daily on GitHub Actions (free). It checks out
an orphan **`data`** branch holding `deals.db` + `report.md`, runs the scan, and
commits the DB back. The data branch — not the Actions cache — preserves comp
history, because the cache evicts after 7 idle days and would erase months of
comps.

Set the repo secrets: `MARKETCHECK_API_KEY`, `TG_BOT_TOKEN`, `TG_CHAT_ID`.

## Inspect

```bash
sqlite3 deals.db "SELECT make, model, COUNT(*), MIN(price), MAX(price)
                  FROM listings GROUP BY make, model ORDER BY 3 DESC;"
```

## Layout

```
cardeals/store.py    SQLite schema, Listing dataclass, WAL, price history
cardeals/sources.py  MarketCheck adapter (only live source)
cardeals/vin.py      NHTSA vPIC decode, trim canonicalization, recalls
cardeals/models.py   EV domain facts: warranty, charge port, ICCU (cited)
cardeals/score.py    Hedonic log-price regression, robust z, discovery mode
cardeals/landed.py   Shipping, MA use tax, doc fees, total landed cost
cardeals/alert.py    Price-drop SQL, Telegram / Pushover push
cardeals/run.py      Daily orchestrator
cardeals/mcp_server.py  Optional: wraps the DB as an MCP server
tests/               Fixture + synthetic tests (no network)
```

See `CLAUDE.md` for invariants and the field-mapping gotchas.
