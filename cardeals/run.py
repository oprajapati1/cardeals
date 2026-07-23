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

# Only cars this model year and newer are collected, scored, and reported.
MIN_YEAR = 2022

DISCOVERY_COLLECT_MIN = 10000   # EV-wide seed floor (skip sub-$10k beaters)
DISCOVERY_COLLECT_MAX = 40000   # EV-wide seed ceiling
DISCOVERY_MIN_YEAR = MIN_YEAR   # discovery ignores cars older than this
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
                make, model, max_price=t["collect_max"], min_year=MIN_YEAR,
                max_pages=PRIMARY_MAX_PAGES)
            new, updated = store.upsert(pulled)
            print(f"{make} {model}: {new} new, {updated} refreshed, {len(pulled)} pulled")
        except Exception:
            print(f"{make} {model} fetch failed:\n{traceback.format_exc()}", file=sys.stderr)

    try:
        ev = sources.fetch_marketcheck_ev(
            min_price=DISCOVERY_COLLECT_MIN, max_price=DISCOVERY_COLLECT_MAX,
            min_year=MIN_YEAR, max_pages=DISCOVERY_MAX_PAGES)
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
    """Score every currently-active 2022+ listing per target (not gated by the
    reported table, so the digest always shows the current best), then rank all
    targets together. Listings first seen within NEW_LISTING_HOURS are marked
    new_today for a 🆕 tag."""
    cutoff_ts = (datetime.now(timezone.utc) - timedelta(hours=NEW_LISTING_HOURS)).isoformat()
    picks: list[Scored] = []
    for t in TARGETS:
        make, model = t["make"], t["model"]
        comps = [dict(r) for r in store.comps(make, model)]
        live = [dict(r) for r in store.active(make, model)
                if (r["price"] or 0) <= t["report_max"]           # report threshold
                and (r["year"] or 0) >= MIN_YEAR]                 # 2022+ only
        new_ids = {r["listing_id"] for r in live if r["first_seen"] >= cutoff_ts}
        scored = score_model(comps, live,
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
            s.new_today = s.listing_id in new_ids
        picks += strong
    picks.sort(key=lambda s: s.rank_score)   # global order across all targets
    return picks


def pick_discovery(store: Store) -> list[Scored]:
    comps = [dict(r) for r in store.all_comps()
             if not _is_primary(r["make"], r["model"])]
    live = [dict(r) for r in store.all_active()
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


def _digest_line(p: Scored, bullet: str = "•") -> str:
    """One compact entry for the Telegram digest. Prices spelled out so they're
    not confused: ask (sticker), est (model's market value), landed (what you
    actually pay incl. shipping + MA tax + fees)."""
    lc = landed_cost(p.price, p.state, seller_type=p.seller_type)
    tag = " 🆕" if p.new_today else ""
    flags = f"\n   ⚠ {', '.join(p.flags)}" if p.flags else ""
    port = f" · {p.charge_port}" if p.charge_port else ""
    return (f"{bullet} {p.year} {p.make} {p.model} {p.trim}{tag} · z={p.deal_score}\n"
            f"   ${p.price:,} ask · est ${p.predicted:,} · ${lc.total:,} landed · "
            f"{p.mileage:,} mi · {p.city} {p.state}{port}{flags}\n"
            f"   {p.url}")


def build_digest(primary: list[Scored], discovery: list[Scored]) -> str:
    """The daily Telegram digest: the standout deal, the best current clean pick
    for each of the four target models, and any discovery outliers. The full
    ranked list rides along as an attached report.md."""
    day = datetime.now().strftime("%Y-%m-%d")
    lines = [f"📊 EV deal digest · {day}", ""]

    clean = [p for p in primary if not (BEATER_FLAGS & set(p.flags))]
    best_per_model: dict[tuple, Scored] = {}
    for p in clean:                       # primary is already globally ranked
        best_per_model.setdefault((p.make.upper(), p.model.upper()), p)

    pool = clean + discovery
    standout = min(pool, key=lambda s: s.deal_score) if pool else None
    if standout:
        lines += ["⭐ STANDOUT DEAL", _digest_line(standout, ""), ""]

    lines.append("BEST CURRENT DEAL PER MODEL")
    for t in TARGETS:
        p = best_per_model.get((t["make"].upper(), t["model"].upper()))
        if p:
            lines.append(_digest_line(p))
        else:
            lines.append(f"• {t['make']} {t['model']}: no clean pick under "
                         f"${t['report_max']:,} today")
    lines.append("")

    if discovery:
        lines.append("🔍 DISCOVERY OUTLIERS (any used EV)")
        for p in discovery:
            lines.append(_digest_line(p))
        lines.append("")

    lines.append(f"{len(primary)} total picks below cutoff — full ranked list "
                 f"attached (report.md).")
    return "\n".join(lines)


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

    with open(args.out, "w") as fh:
        fh.write(body)

    # Daily push: a compact digest (standout + best-per-model + discovery),
    # then the full ranked report.md as an attachment. Best-effort — a notify
    # hiccup (e.g. a Telegram timeout) must never crash the scan and skip the
    # DB commit that follows in CI.
    try:
        digest = build_digest(primary, discovery)
        if alert.send_telegram(digest, parse_mode=None):
            alert.send_telegram_document(args.out, caption="Full ranked list")
    except Exception:
        print(f"alerting failed (non-fatal):\n{traceback.format_exc()}", file=sys.stderr)

    print(body)
    store.close()   # checkpoint WAL into deals.db so CI can commit it cleanly
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
