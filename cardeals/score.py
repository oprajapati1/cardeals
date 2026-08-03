"""Deal scoring.

Method: fit a hedonic price model per (make, model) over every comp you have
observed, then rank live listings by how far below the fitted price they sit.

    log(price) ~ b0 + b1*age + b2*log(mileage) + trim dummies + region dummies

Log price keeps the model multiplicative, which matches how depreciation
behaves, and stops a single $80k outlier from dragging the fit.

Residuals get standardized with median and MAD rather than mean and standard
deviation. Underpriced cars are exactly the fat left tail you are hunting for,
and they would otherwise inflate the scale parameter and hide themselves.

Interpretation of `deal_score`: robust z of the log-price residual. -2.0 means
the asking price sits roughly two robust standard deviations below what
comparable cars ask. Negative is good.

Two scoring passes share this machinery:
  * Primary targets (score_model): known models, cutoff z <= -1.25, and a
    peer-median fallback under MIN_COMPS is acceptable for a cold start.
  * Discovery (score_discovery): every EV grouped by (make, model), each fit
    independently, cutoff z <= -2.5, and NO fallback — a group under MIN_COMPS
    is skipped, because peer-median across unfamiliar models manufactures false
    positives faster than it finds deals.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

import numpy as np

from .models import known_battery_degradation

MIN_COMPS = 60
PRIMARY_CUTOFF = -1.25
DISCOVERY_CUTOFF = -2.5
CURRENT_YEAR = datetime.now().year

WEST = {"CA", "OR", "WA", "NV", "AZ", "UT", "CO", "ID", "MT", "WY", "NM", "AK", "HI"}
SOUTH = {"TX", "FL", "GA", "NC", "SC", "TN", "AL", "MS", "LA", "AR", "OK", "KY", "VA", "WV"}
NE = {"MA", "NY", "NJ", "CT", "RI", "NH", "VT", "ME", "PA", "MD", "DE", "DC"}

# Rough average annual mileage; used to flag cars far above the norm for age.
AVG_ANNUAL_MILES = 13_500


def _region(state: str | None) -> str:
    if not state:
        return "unknown"
    s = state.upper()
    if s in WEST:
        return "west"
    if s in SOUTH:
        return "south"
    if s in NE:
        return "northeast"
    return "midwest"


@dataclass
class Scored:
    listing_id: str
    make: str
    model: str
    year: int
    trim: str
    mileage: int
    price: int
    predicted: int
    deal_score: float
    discount_pct: float
    city: str
    state: str
    source: str
    url: str
    method: str
    flags: list[str]
    vin: str | None = None
    seller_type: str | None = None
    title_status: str | None = None
    one_owner: bool | None = None
    rank_score: float = 0.0   # global ranking key (composite of z + secondary weights)
    new_today: bool = False   # first seen within the "newly listed" window
    # Model-specific annotations, filled in by run.py after scoring.
    warranty_months: int | None = None
    charge_port: str | None = None
    recalls: list[str] = field(default_factory=list)


@dataclass
class RankWeights:
    """Secondary ranking knobs. deal_score (robust z, lower=better) is the base;
    these add a mileage penalty and a model-year bonus in z-units so that, for
    buyers who value low miles and newer cars over the last dollar of residual,
    a low-mileage newer car can outrank a cheaper high-mileage one. Both default
    to 0 (pure residual ranking) — set per-target in run.py."""
    mileage_per_10k: float = 0.0
    per_model_year: float = 0.0
    ref_year: int = CURRENT_YEAR


def composite_rank(s: Scored, w: RankWeights) -> float:
    miles = s.mileage or 0
    return (s.deal_score
            + w.mileage_per_10k * (miles / 10_000.0)
            - w.per_model_year * (s.year - w.ref_year))


def rank(scored: Sequence[Scored], weights: RankWeights | None = None) -> list[Scored]:
    w = weights or RankWeights()
    return sorted(scored, key=lambda s: composite_rank(s, w))


def _design_matrix(rows: Sequence[dict], trims: list[str], regions: list[str]) -> np.ndarray:
    n = len(rows)
    cols = [np.ones(n)]
    cols.append(np.array([CURRENT_YEAR - r["year"] for r in rows], dtype=float))
    cols.append(np.log(np.array([max(r["mileage"] or 1, 1) for r in rows], dtype=float)))
    for t in trims[1:]:  # drop first level as reference
        cols.append(np.array([1.0 if (r["trim"] or "") == t else 0.0 for r in rows]))
    for g in regions[1:]:
        cols.append(np.array([1.0 if _region(r["state"]) == g else 0.0 for r in rows]))
    return np.column_stack(cols)


def _quality_flags(row: dict, *, median_price: float | None = None,
                   battery_recall: bool = False) -> list[str]:
    """Reasons a low price might reflect a problem rather than a bargain.

    This is the "why is this cheap" gate for discovery mode: a big negative
    residual carrying several of these is noise, not a find.
    """
    flags: list[str] = []
    title = (row.get("title_status") or "").lower()
    if any(w in title for w in ("salvage", "rebuilt", "flood", "lemon", "branded", "junk")):
        flags.append("branded-title")

    miles = row.get("mileage") or 0
    age = max(CURRENT_YEAR - row["year"], 1)
    if miles and miles > AVG_ANNUAL_MILES * age * 1.75:
        flags.append("mileage-far-above-norm")
    if miles >= 100_000:
        flags.append("battery-warranty-exhausted")

    if battery_recall:
        flags.append("open-battery-recall")
    if known_battery_degradation(row.get("make"), row.get("model"), row["year"]):
        flags.append("battery-degradation-known")

    price = row.get("price", 0) or 0
    if median_price and price < 0.45 * median_price:
        flags.append("price-implausibly-low-vs-model")
    if price and price < 6000:
        flags.append("very-low-price-verify")

    seller = (row.get("seller_type") or "").lower()
    if seller in ("private", "fsbo", "for sale by owner"):
        if not row.get("vin"):
            flags.append("private-seller-no-vin")
        else:
            flags.append("private-seller")
    return flags


def _mk_scored(row: dict, predicted: float, z: float, method: str,
               flags: list[str]) -> Scored:
    predicted = float(predicted)
    return Scored(
        listing_id=row["listing_id"],
        make=row.get("make", ""),
        model=row.get("model", ""),
        year=row["year"],
        trim=row["trim"] or "unknown",
        mileage=row["mileage"] or 0,
        price=row["price"],
        predicted=int(round(predicted)),
        deal_score=round(z, 2),
        discount_pct=round(100 * (predicted - row["price"]) / predicted, 1) if predicted else 0.0,
        city=row.get("city") or "",
        state=row.get("state") or "",
        source=row.get("source") or "",
        url=row.get("url") or "",
        method=method,
        flags=flags,
        vin=row.get("vin"),
        seller_type=row.get("seller_type"),
        title_status=row.get("title_status"),
        one_owner=bool(row["one_owner"]) if row.get("one_owner") is not None else None,
    )


def score_model(comps: Sequence[dict], candidates: Sequence[dict],
                allow_fallback: bool = True, min_comps: int = MIN_COMPS,
                battery_recall_years: set[int] | None = None) -> list[Scored]:
    """comps: every listing observed for this model. candidates: live ones to rank.

    allow_fallback=False (discovery) skips a thin model instead of peer-median.
    battery_recall_years: model years to mark with an open-battery-recall flag.
    """
    comps = [c for c in comps if c["mileage"] and c["price"] and c["year"]]
    # A listing with no reported mileage cannot be placed on the price curve;
    # scoring it treats "unknown" as ~0 miles and manufactures a fake bargain
    # (the classic MarketCheck null-miles false positive). Drop such candidates.
    candidates = [c for c in candidates if c["mileage"] and c["price"] and c["year"]]
    if not candidates:
        return []

    recall_years = battery_recall_years or set()
    median_price = float(np.median([c["price"] for c in comps])) if comps else None

    if len(comps) < min_comps:
        if not allow_fallback:
            return []  # discovery: a thin group is skipped, never guessed
        return _percentile_fallback(comps, candidates, median_price, recall_years)

    trims = sorted({(c["trim"] or "") for c in comps})
    regions = sorted({_region(c["state"]) for c in comps})

    X = _design_matrix(comps, trims, regions)
    y = np.log(np.array([c["price"] for c in comps], dtype=float))
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)

    resid = y - X @ beta
    med = float(np.median(resid))
    mad = float(np.median(np.abs(resid - med))) * 1.4826
    if mad < 1e-6:
        mad = float(np.std(resid)) or 1e-6

    Xc = _design_matrix(candidates, trims, regions)
    pred_log = Xc @ beta
    out: list[Scored] = []
    for row, pl in zip(candidates, pred_log):
        predicted = float(np.exp(pl))
        r = float(np.log(row["price"]) - pl)
        z = (r - med) / mad
        flags = _quality_flags(row, median_price=median_price,
                               battery_recall=row["year"] in recall_years)
        if (row["trim"] or "") not in trims:
            flags.append("unseen-trim-prediction-weak")
        out.append(_mk_scored(row, predicted, z, "hedonic", flags))
    out.sort(key=lambda s: s.deal_score)
    return out


def _percentile_fallback(comps: Sequence[dict], candidates: Sequence[dict],
                         median_price: float | None,
                         recall_years: set[int]) -> list[Scored]:
    """Cold start for PRIMARY targets only. Compare each candidate against comps
    within +/-1 model year and +/-15k miles. Crude, honest, good enough for the
    first few weeks. Never used for discovery."""
    out: list[Scored] = []
    for row in candidates:
        peers = [
            c["price"]
            for c in comps
            if abs(c["year"] - row["year"]) <= 1
            and abs((c["mileage"] or 0) - (row["mileage"] or 0)) <= 15000
            and c["listing_id"] != row["listing_id"]
        ]
        if len(peers) < 5:
            continue
        median = float(np.median(peers))
        z = round((row["price"] - median) / median * 10, 2)
        flags = _quality_flags(row, median_price=median_price,
                               battery_recall=row["year"] in recall_years)
        out.append(_mk_scored(row, median, z, f"peer-median(n={len(peers)})", flags))
    out.sort(key=lambda s: s.deal_score)
    return out


def score_discovery(comps: Sequence[dict], candidates: Sequence[dict],
                    min_comps: int = MIN_COMPS) -> list[Scored]:
    """Discovery pass across all EVs. Groups both comps and candidates by
    (make, model), fits each group independently, and skips any group with
    fewer than min_comps observations. No fallback."""
    cg: dict[tuple, list[dict]] = defaultdict(list)
    ag: dict[tuple, list[dict]] = defaultdict(list)
    for r in comps:
        cg[(r["make"], r["model"])].append(r)
    for r in candidates:
        ag[(r["make"], r["model"])].append(r)

    out: list[Scored] = []
    for key, cand in ag.items():
        out.extend(score_model(cg.get(key, []), cand,
                               allow_fallback=False, min_comps=min_comps))
    out.sort(key=lambda s: s.deal_score)
    return out
