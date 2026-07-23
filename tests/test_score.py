"""Scoring tests on synthetic data drawn from a known price curve.

We generate a realistic comp population, plant known-underpriced cars, and
assert the scorer surfaces them while NOT surfacing a fairly-priced control.
Separate tests cover the false-positive guards: a salvage car that is cheap for
a bad reason must carry a title flag (not read as a clean top pick), and a
thin model group must be skipped by discovery rather than scored.
"""
import numpy as np

from cardeals.score import (CURRENT_YEAR, DISCOVERY_CUTOFF, MIN_COMPS,
                            score_discovery, score_model)
STATES = ["MA", "CA", "TX", "NY", "FL", "OH"]
TRIMS = ["Long Range", "Standard Range"]


def _price_from_curve(year, miles, trim):
    """Known generative curve: log-linear in age and log-miles, plus a trim
    premium. This is the ground truth the regression should recover."""
    age = CURRENT_YEAR - year
    log_p = (10.95 - 0.085 * age - 0.14 * np.log(max(miles, 1) / 30000.0)
             + (0.06 if trim == "Long Range" else 0.0))
    return float(np.exp(log_p))


def _row(i, year, miles, price, trim, make="Tesla", model="Model 3",
         title="clean", seller="dealer", vin_ok=True):
    return {
        "listing_id": f"L{i:05d}", "make": make, "model": model, "year": year,
        "trim": trim, "mileage": int(miles), "price": int(round(price)),
        "city": "City", "state": STATES[i % len(STATES)], "source": "marketcheck",
        "url": f"http://x/{i}", "title_status": title, "seller_type": seller,
        "vin": (f"VIN{i:014d}" if vin_ok else None),
    }


def _population(n=300, seed=7):
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n):
        year = int(rng.integers(2019, CURRENT_YEAR + 1))
        miles = float(rng.uniform(8000, 120000))
        trim = TRIMS[int(rng.integers(0, 2))]
        fair = _price_from_curve(year, miles, trim)
        price = fair * float(rng.lognormal(0, 0.06))  # tight ~6% market noise
        rows.append(_row(i, year, miles, price, trim))
    return rows


def test_planted_underpriced_rank_top8_control_does_not():
    rows = _population(300)
    # Plant 3 clearly-underpriced clean cars (30% below the curve).
    planted_ids = []
    for k, i in enumerate((1000, 1001, 1002)):
        year, miles, trim = 2022, 35000 + 5000 * k, "Long Range"
        fair = _price_from_curve(year, miles, trim)
        rows.append(_row(i, year, miles, fair * 0.70, trim))
        planted_ids.append(f"L{i:05d}")
    # A fairly-priced control sitting right on the curve.
    control = _row(2000, 2022, 40000, _price_from_curve(2022, 40000, "Long Range"),
                   "Long Range")
    rows.append(control)

    scored = score_model(rows, rows)  # comps == candidates
    order = [s.listing_id for s in scored]  # sorted ascending (most underpriced first)
    top8 = set(order[:8])

    assert set(planted_ids).issubset(top8), (
        f"planted underpriced cars not all in top 8: {order[:8]}")
    assert control["listing_id"] not in top8, "fairly-priced control wrongly surfaced"
    # Planted cars should be strongly negative.
    by_id = {s.listing_id: s for s in scored}
    for pid in planted_ids:
        assert by_id[pid].deal_score < -1.25


def test_salvage_car_gets_title_flag_not_clean_top_pick():
    rows = _population(300)
    # Salvage car priced 35% under the curve — cheap for a bad reason.
    year, miles = 2022, 30000
    fair = _price_from_curve(year, miles, "Long Range")
    salvage = _row(3000, year, miles, fair * 0.65, "Long Range", title="salvage")
    rows.append(salvage)

    scored = score_model(rows, rows)
    by_id = {s.listing_id: s for s in scored}
    s = by_id["L03000"]

    # It scores as an outlier (that's expected) but MUST carry the title flag...
    assert s.deal_score < -1.25
    assert "branded-title" in s.flags
    # ...and must NOT appear among clean picks once branded titles are excluded,
    # which is exactly how run.py filters discovery alerts.
    clean_top = [x for x in scored if "branded-title" not in x.flags][:8]
    assert all(x.listing_id != "L03000" for x in clean_top)


def test_discovery_skips_thin_model_group():
    # Well-populated group (should be scored) ...
    big = _population(120)
    # ... plus a thin 12-observation group for an unfamiliar model.
    thin = []
    for i in range(12):
        thin.append(_row(9000 + i, 2021, 40000 + 1000 * i, 15000, "Base",
                         make="Rivian", model="R1T"))
    # Plant an apparent bargain inside the thin group.
    thin.append(_row(9999, 2021, 40000, 8000, "Base", make="Rivian", model="R1T"))

    assert len(thin) < MIN_COMPS  # sanity: the thin group is below the floor
    comps = big + thin
    candidates = big + thin
    scored = score_discovery(comps, candidates)

    surfaced_models = {(s.make, s.model) for s in scored}
    assert ("Rivian", "R1T") not in surfaced_models, (
        "discovery scored a thin group instead of skipping it")
    # The well-populated Tesla group can still be scored.
    assert ("Tesla", "Model 3") in surfaced_models


def test_discovery_cutoff_is_stricter_than_primary():
    assert DISCOVERY_CUTOFF < -1.25


def test_early_leaf_gets_battery_degradation_flag():
    # An old 1st-gen Leaf is cheap because its pack is worn, not because it's a
    # deal — it must carry the degradation flag so discovery can skip it.
    big = _population(120)
    leaf = _row(8000, 2012, 55000, 3200, "SL", make="Nissan", model="LEAF")
    scored = score_model(big + [leaf], [leaf], allow_fallback=False, min_comps=1)
    assert scored, "leaf should have been scored in this setup"
    assert "battery-degradation-known" in scored[0].flags
    # A modern Leaf is not flagged for degradation.
    modern = _row(8001, 2023, 20000, 18000, "SV", make="Nissan", model="LEAF")
    s2 = score_model(big + [modern], [modern], allow_fallback=False, min_comps=1)
    assert "battery-degradation-known" not in s2[0].flags
