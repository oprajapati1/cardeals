"""Daily entry point: pull MarketCheck, score, report the standouts.

    python -m cardeals.run --db deals.db --out report.md
    python -m cardeals.run --db deals.db --out report.md --skip-fetch   # re-score only

Environment:
    MARKETCHECK_API_KEY   required for nationwide dealer coverage
    TG_BOT_TOKEN / TG_CHAT_ID          optional, Telegram push
    PUSHOVER_TOKEN / PUSHOVER_USER     optional, alternative push

Quota budget (MarketCheck plan = 500 calls/month, 1 search page = 1 call):
    primary: len(TARGETS) * PRIMARY_MAX_PAGES  = 4 * 3 = 12 calls
    discovery: DISCOVERY_MAX_PAGES             = 3 calls
    ~= 15 calls/run * ~30 days ~= 450/month, under the 500 cap. Bump the page
    constants only if you move to a bigger plan.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from datetime import datetime, timedelta, timezone

from . import alert, models, sources, vin
from .landed import landed_cost
from .score import (DISCOVERY_CUTOFF, PRIMARY_CUTOFF, RankWeights, Scored,
                    composite_rank, score_discovery, score_model)
from .store import Store

# Collect wider than we report so the regression learns the full price curve,
# then filter the report tighter. (Phase 3.1: two separate thresholds.)
TARGETS = [
    {"make": "BMW", "model": "i4", "collect_max": 45000, "report_max": 35000,
     "weights": RankWeights()},
    {"make": "Tesla", "model": "Model 3", "collect_max": 45000, "report_max": 35000,
     "weights": RankWeights()},
    # Ioniqs: mileage and model year matter more than the last dollar of price,
    # so the secondary ranking weights are non-zero. battery_recall_years marks
    # ICCU-affected years for the open-battery-recall flag.
    {"make": "Hyundai", "model": "Ioniq 5", "collect_max": 38000, "report_max": 30000,
     "weights": RankWeights(mileage_per_10k=0.15, per_model_year=0.20),
     "battery_recall_years": {2022, 2023, 2024}},
    {"make": "Hyundai", "model": "Ioniq 6", "collect_max": 38000, "report_max": 30000,
     "weights": RankWeights(mileage_per_10k=0.15, per_model_year=0.20),
     "battery_recall_years": {2023, 2024, 2025}},
]
# Uppercased for case-insensitive matching: MarketCheck returns model casing
# that varies from ours (e.g. "IONIQ 5" vs our "Ioniq 5").
PRIMARY_MODELS = {(t["make"].upper(), t["model"].upper()) for t in TARGETS}


def _is_primary(make: str, model: str) -> bool:
    return ((make or "").upper(), (model or "").upper()) in PRIMARY_MODELS

DISCOVERY_COLLECT_MIN = 10000   # EV-wide seed floor (skip sub-$10k beaters)
DISCOVERY_COLLECT_MAX = 40000   # EV-wide seed ceiling
DISCOVERY_MIN_YEAR = 2019       # discovery ignores cars older than this
DISCOVERY_MIN_PRICE = 10000     # ...and cheaper than this
DISCOVERY_TOP_N = 5             # cap discovery alert volume
PRIMARY_MAX_PAGES = 3
DISCOVERY_MAX_PAGES = 3

# Flags that mean "cheap for a bad reason" — a discovery outlier carrying any of
# these is noise, not a find, so it never gets alerted.
BEATER_FLAGS = {"branded-title", "battery-warranty-exhausted",
                "mileage-far-above-norm", "very-low-price-verify",
                "price-implausibly-low-vs-model", "battery-degradation-known"}

NEW_LISTING_HOURS = 36          # "newly listed" window for the digest
_recall_cache: dict[tuple, list[dict]] = {}


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------

def collect(store: Store) -> None:
    for t in TARGETS:
        make, model = t["make"], t["model"]
        try:
            pulled = sources.fetch_marketcheck(
                make, model, max_price=t["collect_max"], max_pages=PRIMARY_MAX_PAGES)
            new, updated = store.upsert(pulled)
            print(f"{make} {model}: {new} new, {updated} refreshed, {len(pulled)} pulled")
        except Exception:
            print(f"{make} {model} fetch failed:\n{traceback.format_exc()}", file=sys.stderr)

    try:
        ev = sources.fetch_marketcheck_ev(
            min_price=DISCOVERY_COLLECT_MIN, max_price=DISCOVERY_COLLECT_MAX,
            max_pages=DISCOVERY_MAX_PAGES)
        new, updated = store.upsert(ev)
        print(f"discovery EVs: {new} new, {updated} refreshed, {len(ev)} pulled")
    except Exception:
        print(f"discovery fetch failed:\n{traceback.format_exc()}", file=sys.stderr)

    try:
        decoded = vin.enrich_store(store.conn)
        print(f"vin: decoded {decoded} new VINs")
    except Exception:
        print(f"vin enrichment failed:\n{traceback.format_exc()}", file=sys.stderr)


# --------------------------------------------------------------------------
# Model-specific report enrichment
# --------------------------------------------------------------------------

def _open_recalls(make: str, model: str, year: int) -> list[dict]:
    key = (make, model, year)
    if key not in _recall_cache:
        try:
            _recall_cache[key] = vin.open_recalls(make, model, year)
        except Exception:
            _recall_cache[key] = []
    return _recall_cache[key]


def enrich_ioniq(s: Scored) -> None:
    """Attach warranty months, charge port, and open ICCU campaigns (Phase 3.5)."""
    s.warranty_months = models.warranty_remaining_months(s.year, s.mileage)
    s.charge_port = models.charge_port(s.make, s.model, s.year)
    campaigns = models.iccu_campaigns(_open_recalls(s.make, s.model, s.year))
    s.recalls = campaigns
    if campaigns and "open-battery-recall" not in s.flags:
        s.flags.append("open-battery-recall")


# --------------------------------------------------------------------------
# Scoring passes
# --------------------------------------------------------------------------

def pick_primary(store: Store) -> list[Scored]:
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(hours=NEW_LISTING_HOURS)).isoformat()
    picks: list[Scored] = []
    for t in TARGETS:
        make, model = t["make"], t["model"]
        comps = [dict(r) for r in store.comps(make, model)]
        live = [dict(r) for r in store.unreported_active(make, model)
                if (r["price"] or 0) <= t["report_max"]]        # report threshold
        fresh = [r for r in live if r["first_seen"] >= cutoff_ts]
        scored = score_model(comps, fresh or live,
                             battery_recall_years=t.get("battery_recall_years"))
        strong = [s for s in scored if s.deal_score <= PRIMARY_CUTOFF]
        if model.startswith("Ioniq"):
            for s in strong:
                enrich_ioniq(s)
        # Record each pick's composite (z + this target's secondary weights) so
        # picks from all targets can be ranked together. deal_score is a robust
        # z standardized per-model, so it's comparable across models; the weights
        # refine ordering within a target (e.g. low-mileage Ioniqs first).
        for s in strong:
            s.rank_score = composite_rank(s, t["weights"])
        picks += strong
    picks.sort(key=lambda s: s.rank_score)   # global order across all targets
    return picks


def pick_discovery(store: Store) -> list[Scored]:
    comps = [dict(r) for r in store.all_comps()
             if not _is_primary(r["make"], r["model"])]
    live = [dict(r) for r in store.all_active_unreported()
            if not _is_primary(r["make"], r["model"])]
    scored = score_discovery(comps, live)
    strong = [s for s in scored if s.deal_score <= DISCOVERY_CUTOFF]
    # A real find is a big negative residual with NO "cheap for a bad reason"
    # signal: recent enough, not dirt-cheap, and carrying no beater flags.
    clean = [s for s in strong
             if s.year >= DISCOVERY_MIN_YEAR
             and s.price >= DISCOVERY_MIN_PRICE
             and not (BEATER_FLAGS & set(s.flags))]
    clean.sort(key=lambda s: s.deal_score)
    return clean[:DISCOVERY_TOP_N]


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def _pick_block(p: Scored) -> list[str]:
    lc = landed_cost(p.price, p.state, seller_type=p.seller_type)
    lines = [f"## {p.year} {p.make} {p.model} {p.trim} — "
             f"${p.price:,} ask / ${lc.total:,} landed"]
    lines.append(f"- Model estimate: ${p.predicted:,} ({p.discount_pct:+.1f}% under)")
    lines.append(f"- Score: {p.deal_score} ({p.method})")
    lines.append(f"- Landed adds ${lc.premium_over_asking:,} "
                 f"(transport ${lc.shipping:,}, tax ${lc.sales_tax:,}, "
                 f"doc ${lc.doc_fee:,}, {lc.distance_mi:,} mi)")
    lines.append(f"- {p.mileage:,} mi | {p.city}, {p.state} | via {p.source}")
    if p.charge_port:
        extra = " (needs adapter for Tesla Superchargers)" if p.charge_port == "CCS" else ""
        lines.append(f"- Charge port: {p.charge_port}{extra}")
    if p.warranty_months is not None:
        lines.append(f"- Battery warranty remaining (federal 8yr/100k floor): "
                     f"~{p.warranty_months} months")
    if p.recalls:
        lines.append(f"- OPEN ICCU recall campaigns: {', '.join(p.recalls)}")
    if p.flags:
        lines.append(f"- Check: {', '.join(p.flags)}")
    if p.url:
        lines.append(f"- {p.url}")
    lines.append("")
    return lines


def render(primary: list[Scored], discovery: list[Scored]) -> str:
    day = datetime.now().strftime("%Y-%m-%d")
    lines = [f"# EV deal scan {day}", ""]

    lines.append("## Primary targets")
    lines.append("")
    if primary:
        lines.append(f"{len(primary)} listing(s) below z={PRIMARY_CUTOFF}.")
        lines.append("")
        for p in primary:
            lines += _pick_block(p)
    else:
        lines.append("Nothing crossed the primary threshold today.")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(f"## Discovery — statistical outliers across all used EVs (z <= {DISCOVERY_CUTOFF})")
    lines.append("")
    if discovery:
        lines.append("Strange listings worth a look. Verify hard — most large "
                     "outliers are data errors or hidden problems.")
        lines.append("")
        for p in discovery:
            lines += _pick_block(p)
    else:
        lines.append("No discovery outliers cleared the bar today.")
        lines.append("")
    return "\n".join(lines)


def select_alerts(primary: list[Scored], cap: int = 6) -> list[Scored]:
    """Pick which primary deals hit the phone. Two goals: alert only clean cars
    (no beater flags), and guarantee representation — the best clean pick of
    each target model appears before any model gets a second slot. This is a
    "watch these four models" tool, so a strong clean i4 shouldn't crowd out the
    best clean Model 3. report.md still carries the full ranked list."""
    clean = [p for p in primary if not (BEATER_FLAGS & set(p.flags))]  # global-sorted
    chosen: list[Scored] = []
    seen: set = set()
    for p in clean:                      # round 1: best clean pick of each model
        if (p.make.upper(), p.model.upper()) not in seen:
            chosen.append(p)
            seen.add((p.make.upper(), p.model.upper()))
    for p in clean:                      # then fill with the next best overall
        if p not in chosen:
            chosen.append(p)
    return sorted(chosen[:cap], key=lambda p: p.rank_score)


def _triggers(picks: list[Scored], kind: str) -> list[alert.Trigger]:
    """Build push notifications. The body spells out the three prices so they're
    not confused: ask (sticker), est market (what the model says it's worth),
    and landed (ask + shipping + MA tax + fees — what you actually pay)."""
    out = []
    for p in picks:
        lc = landed_cost(p.price, p.state, seller_type=p.seller_type)
        flagnote = f"\n⚠ {', '.join(p.flags)}" if p.flags else ""
        headline = f"{p.year} {p.make} {p.model} {p.trim}"
        body = (f"${p.price:,} ask · est market ${p.predicted:,} · "
                f"${lc.total:,} landed · z={p.deal_score}\n"
                f"{p.mileage:,} mi · {p.city} {p.state} · via {p.source}{flagnote}")
        out.append(alert.Trigger(kind, p.listing_id, headline, body, p.url or ""))
    return out


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="deals.db")
    ap.add_argument("--out", default="report.md")
    ap.add_argument("--skip-fetch", action="store_true")
    args = ap.parse_args()

    store = Store(args.db)
    if not args.skip_fetch:
        collect(store)

    primary = pick_primary(store)
    discovery = pick_discovery(store)
    body = render(primary, discovery)

    drops = alert.price_drops(store.conn)
    if drops:
        body += "\n## Price drops on tracked listings\n\n"
        for d in drops:
            pct = 100 * (d["first_price"] - d["current_price"]) / d["first_price"]
            body += (f"- {d['year']} {d['trim']}: ${d['first_price']:,} -> "
                     f"${d['current_price']:,} ({pct:.1f}% off, "
                     f"{d['days_listed']:.0f} days listed) {d['url']}\n")

    alert.dispatch(_triggers(select_alerts(primary), "NEW")
                   + _triggers(discovery, "DISCOVERY"))

    with open(args.out, "w") as fh:
        fh.write(body)
    store.mark_reported([p.listing_id for p in primary + discovery])
    print(body)
    store.close()   # checkpoint WAL into deals.db so CI can commit it cleanly
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
