"""Daily entry point: pull MarketCheck, score, report the standouts.

    python -m cardeals.run --db deals.db --out report.md
    python -m cardeals.run --db deals.db --out report.md --skip-fetch   # re-score only

Environment:
    MARKETCHECK_API_KEY   required for nationwide dealer coverage
    TG_BOT_TOKEN / TG_CHAT_ID          optional, Telegram push
    PUSHOVER_TOKEN / PUSHOVER_USER     optional, alternative push

Quota budget (MarketCheck plan = 500 calls/month, 1 search page = 1 call):
    3 targets * PRIMARY_MAX_PAGES pages, + one extra Ioniq 5 (2025+) pull
    ~= 14 calls/run * ~30 days ~= 420/month, under the 500 cap. Bump the page
    constant only if you move to a bigger plan.
"""

from __future__ import annotations

import argparse
import sys
import traceback
from datetime import datetime, timedelta, timezone

from . import alert, models, sources, vin
from .landed import landed_cost
from .score import (PRIMARY_CUTOFF, RankWeights, Scored, composite_rank,
                    score_model)
from .store import Store

# Three targets only. Each collects wider (for comps / the price curve) than it
# reports, and by a lower model year than it reports, so the regression stays
# well-fed while the report shows only what you'd actually buy.
#   collect_min_year : how far back to pull for COMPS (price model quality)
#   report_min_year  : oldest model year shown/alerted
#   trim_pref        : trims to float to the top within a model (soft, not a filter)
# Ioniq 5 is 2025+ in the report (native NACS port, no ICCU recall); 2022-2024
# are still collected silently as comps. A dedicated 2025+ pull guarantees those
# newer cars land in the DB even though they aren't the cheapest.
TARGETS = [
    {"make": "BMW", "model": "i4", "collect_max": 45000, "report_max": 35000,
     "collect_min_year": 2022, "report_min_year": 2022,
     "weights": RankWeights(), "trim_pref": ("eDrive40",)},
    {"make": "Tesla", "model": "Model 3", "collect_max": 45000, "report_max": 35000,
     "collect_min_year": 2022, "report_min_year": 2022,
     "weights": RankWeights(), "trim_pref": ()},
    {"make": "Hyundai", "model": "Ioniq 5", "collect_max": 45000, "report_max": 35000,
     "collect_min_year": 2022, "report_min_year": 2025,
     "weights": RankWeights(mileage_per_10k=0.15, per_model_year=0.20),
     "trim_pref": (), "battery_recall_years": {2022, 2023, 2024}},
]

PRIMARY_MAX_PAGES = 4           # 3 targets * 4 = 12, + Ioniq5 2025 pull ~= 14/day
STALE_DAYS = 4                  # unseen this long -> drop from "available"
TRIM_PREF_BONUS = 0.5           # rank_score bump for a preferred trim (e.g. eDrive40)
NEW_LISTING_HOURS = 36          # "newly listed" window for the 🆕 tag

# "Cheap for a bad reason" flags — the digest won't surface a car carrying any,
# even if its carfax is clean (e.g. a clean-title 1-owner car with 130k miles).
BEATER_FLAGS = {"branded-title", "battery-warranty-exhausted",
                "mileage-far-above-norm", "very-low-price-verify",
                "price-implausibly-low-vs-model", "battery-degradation-known"}

_recall_cache: dict[tuple, list[dict]] = {}


# --------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------

def collect(store: Store) -> None:
    for t in TARGETS:
        make, model = t["make"], t["model"]
        try:
            pulled = sources.fetch_marketcheck(
                make, model, max_price=t["collect_max"],
                min_year=t["collect_min_year"], max_pages=PRIMARY_MAX_PAGES)
            # If we report a newer floor than we collect (Ioniq 5: report 2025+,
            # collect 2022+), pull the newer band explicitly — sorted cheapest,
            # those newer cars would otherwise never appear in the pages.
            if t["report_min_year"] > t["collect_min_year"]:
                pulled += sources.fetch_marketcheck(
                    make, model, max_price=t["report_max"],
                    min_year=t["report_min_year"], max_pages=PRIMARY_MAX_PAGES)
            new, updated = store.upsert(pulled)
            print(f"{make} {model}: {new} new, {updated} refreshed, {len(pulled)} pulled")
        except Exception:
            print(f"{make} {model} fetch failed:\n{traceback.format_exc()}", file=sys.stderr)

    try:
        gone = store.deactivate_stale(STALE_DAYS)
        print(f"deactivated {gone} stale listing(s) (unseen > {STALE_DAYS}d)")
    except Exception:
        print(f"stale sweep failed:\n{traceback.format_exc()}", file=sys.stderr)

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
                if (r["price"] or 0) <= t["report_max"]            # report price cap
                and (r["year"] or 0) >= t["report_min_year"]]      # report year floor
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
        # refine ordering within a target (e.g. low-mileage Ioniqs first). A
        # preferred trim (eDrive40) gets a small bump so it floats up among peers.
        prefs = tuple(p.lower() for p in t.get("trim_pref", ()))
        for s in strong:
            s.rank_score = composite_rank(s, t["weights"])
            if prefs and any(p in (s.trim or "").lower() for p in prefs):
                s.rank_score -= TRIM_PREF_BONUS
            s.new_today = s.listing_id in new_ids
        picks += strong
    picks.sort(key=lambda s: s.rank_score)   # global order across all targets
    return picks


# --------------------------------------------------------------------------
# Carfax cleanliness (the only history signals MarketCheck exposes)
# --------------------------------------------------------------------------

def _title_branded(p: Scored) -> bool:
    """A branded/salvage/etc. title word was detected. Note: title_status is
    None for most cars — MarketCheck's carfax_clean_title is a sparse POSITIVE
    confirmation (True only ~8% of the time), so False/None means 'unconfirmed',
    NOT 'branded'."""
    return bool(p.title_status) and p.title_status != "clean"


def _is_clean_carfax(p: Scored) -> bool:
    """The 'look here first' tier. MarketCheck exposes only two history signals,
    and only one is well-populated — single owner (carfax_1_owner). So Tier 1 is
    single-owner AND not branded. A carfax-confirmed clean title, when present,
    is shown as a bonus. A full accident/service Carfax is a paid per-VIN pull
    you run on the shortlist; this just floats the strongest signals up."""
    return p.one_owner is True and not _title_branded(p)


def _carfax_label(p: Scored) -> str:
    if _title_branded(p):
        return f"{p.title_status.upper()} TITLE ⚠️"
    if p.one_owner is True:
        owner = "1 owner"
    elif p.one_owner is False:
        owner = "multiple/unconfirmed owners"
    else:
        owner = "owner count unknown"
    title = "clean title ✓" if p.title_status == "clean" else "title not carfax-confirmed"
    tick = " ✅" if _is_clean_carfax(p) else ""
    return f"{owner}, {title}{tick}"


def _is_good_pick(p: Scored) -> bool:
    """What the digest surfaces: clean carfax AND no 'cheap for a bad reason'
    flag (branded title, worn-out battery, sky-high miles, etc.)."""
    return _is_clean_carfax(p) and not (BEATER_FLAGS & set(p.flags))


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def _pick_block(p: Scored) -> list[str]:
    lc = landed_cost(p.price, p.state, seller_type=p.seller_type)
    tag = " 🆕" if p.new_today else ""
    lines = [f"## {p.year} {p.make} {p.model} {p.trim}{tag} — "
             f"${p.price:,} ask / ${lc.total:,} landed"]
    lines.append(f"- Carfax: {_carfax_label(p)}")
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


def render(primary: list[Scored]) -> str:
    """The full 'truth doc', tiered: clean-carfax cars (clean title + 1 owner)
    first, everything else below. Both tiers keep the global deal ranking."""
    day = datetime.now().strftime("%Y-%m-%d")
    lines = [f"# EV deal scan {day}", "",
             f"{len(primary)} available listing(s) below z={PRIMARY_CUTOFF} "
             f"across BMW i4, Tesla Model 3, Hyundai Ioniq 5.", ""]

    clean = [p for p in primary if _is_clean_carfax(p)]
    other = [p for p in primary if not _is_clean_carfax(p)]

    lines += [f"## ✅ Single-owner, not branded — look here first ({len(clean)})",
              "*Carfax-confirmed clean title marked with ✓. MarketCheck can't see "
              "accident history — run a full Carfax on your shortlist.*", ""]
    if clean:
        for p in clean:
            lines += _pick_block(p)
    else:
        lines += ["None today.", ""]

    lines += ["---", "", f"## ⚠️ Everything else — unconfirmed owner, or flagged "
              f"({len(other)})", ""]
    if other:
        for p in other:
            lines += _pick_block(p)
    else:
        lines += ["None today.", ""]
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
            f"{p.mileage:,} mi · {p.city} {p.state}{port}\n"
            f"   carfax: {_carfax_label(p)}{flags}\n"
            f"   {p.url}")


def build_digest(primary: list[Scored]) -> str:
    """The daily Telegram digest, built ONLY from good picks (clean carfax + no
    beater flags): the standout deal and the best current pick per target model.
    The full tiered report.md rides along as an attached document."""
    day = datetime.now().strftime("%Y-%m-%d")
    lines = [f"📊 EV deal digest · {day}", ""]

    good = [p for p in primary if _is_good_pick(p)]   # primary already global-ranked
    best_per_model: dict[tuple, Scored] = {}
    for p in good:
        best_per_model.setdefault((p.make.upper(), p.model.upper()), p)

    standout = min(good, key=lambda s: s.deal_score) if good else None
    if standout:
        lines += ["⭐ STANDOUT DEAL", _digest_line(standout, ""), ""]

    lines.append("BEST SINGLE-OWNER DEAL PER MODEL")
    for t in TARGETS:
        p = best_per_model.get((t["make"].upper(), t["model"].upper()))
        if p:
            lines.append(_digest_line(p))
        else:
            lines.append(f"• {t['make']} {t['model']}: no single-owner clean pick "
                         f"under ${t['report_max']:,} today")
    lines.append("")

    n_clean = sum(1 for p in primary if _is_clean_carfax(p))
    lines.append(f"{n_clean} single-owner of {len(primary)} available picks — "
                 f"full tiered list attached (report.md).")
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
    body = render(primary)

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

    # Daily push: a compact digest (standout + best clean-carfax per model),
    # then the full tiered report.md as an attachment. Best-effort — a notify
    # hiccup (e.g. a Telegram timeout) must never crash the scan and skip the
    # DB commit that follows in CI.
    try:
        digest = build_digest(primary)
        if alert.send_telegram(digest, parse_mode=None):
            alert.send_telegram_document(args.out, caption="Full ranked list")
    except Exception:
        print(f"alerting failed (non-fatal):\n{traceback.format_exc()}", file=sys.stderr)

    print(body)
    store.close()   # checkpoint WAL into deals.db so CI can commit it cleanly
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
