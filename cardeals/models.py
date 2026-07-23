"""Model-specific EV domain knowledge.

Kept out of score.py/run.py so the generic scorer stays model-agnostic and the
facts below have one home with their citations. Every figure here was verified
against a primary/authoritative source in 2026-07 (see comments); do not edit
without re-checking, because these materially change a used car's value.
"""

from __future__ import annotations

from datetime import datetime

CURRENT_YEAR = datetime.now().year

# --------------------------------------------------------------------------
# Battery warranty
# --------------------------------------------------------------------------
# US federal rules require EV/PHEV high-voltage traction batteries to carry a
# minimum warranty of 8 years / 100,000 miles, whichever comes first, and that
# coverage TRANSFERS to subsequent owners (it follows the car, not the buyer),
# unless the car is salvage-branded or heavily modified.
# Source: https://recharged.com/articles/federal-ev-battery-warranty-guide
#
# Hyundai advertises 10 yr / 100k on the EV battery, but that generous term is
# original-owner-oriented and sources disagree on how much transfers. For a
# USED buyer the defensible, guaranteed-transferable coverage is the federal
# 8/100k floor, so warranty_remaining_months is computed from that. A car still
# inside the original-owner Hyundai term is upside, not something to bank on.
FEDERAL_BATTERY_WARRANTY_YEARS = 8
FEDERAL_BATTERY_WARRANTY_MILES = 100_000


def warranty_remaining_months(year: int, mileage: int | None,
                              now_year: int = CURRENT_YEAR) -> int:
    """Months of federally-guaranteed, transferable battery coverage left.

    Approximates in-service date as the model year. Returns 0 once the mileage
    cap is already exceeded (miles bind before time), else the time remaining.
    """
    if mileage is not None and mileage >= FEDERAL_BATTERY_WARRANTY_MILES:
        return 0
    expiry_year = year + FEDERAL_BATTERY_WARRANTY_YEARS
    return max(0, (expiry_year - now_year) * 12)


# --------------------------------------------------------------------------
# Charge port  (NACS vs CCS)
# --------------------------------------------------------------------------
# The Hyundai Ioniq line moved to a native NACS port for model year 2025, which
# is also when US assembly (Georgia Metaplant) began. 2022-2024 cars use CCS1
# and were built in Korea. A CCS car needs an adapter to use Tesla Superchargers
# — real cost and friction in New England, where Superchargers dominate.
# Source: https://electrek.co/2024/11/08/2025-hyundai-ioniq-5-starts-44k-more-range-nacs-port/
# Keyed case-insensitively: MarketCheck model casing varies ("IONIQ 5").
NACS_CHANGEOVER_YEAR = {"ioniq 5": 2025, "ioniq 6": 2025}


def charge_port(make: str, model: str, year: int) -> str | None:
    """'NACS', 'CCS', or None if we don't have a rule for this model."""
    changeover = NACS_CHANGEOVER_YEAR.get((model or "").strip().lower())
    if changeover is None:
        return None
    return "NACS" if year >= changeover else "CCS"


# --------------------------------------------------------------------------
# ICCU (Integrated Charging Control Unit) recall campaigns
# --------------------------------------------------------------------------
# 2022-2024 Ioniq 5 / 2023-2025 Ioniq 6 ICCU failures cause loss of 12V
# charging and can strand the car. NHTSA campaigns 24V204000 and 24V868000
# cover it (Component "ELECTRICAL SYSTEM:12V/24V/48V BATTERY"). An unaddressed
# ICCU campaign on a cheap early car is a red flag, not a bargain.
# Source: https://insideevs.com/features/752768/hyundai-kia-genesis-iccu-failure/
_ICCU_CAMPAIGNS = {"24V204000", "24V868000"}
_ICCU_SIGNALS = ("iccu", "integrated charging control", "12v/24v/48v battery",
                 "loss of motive power", "charging control unit")


# --------------------------------------------------------------------------
# Known battery-degradation model years
# --------------------------------------------------------------------------
# Some EVs have batteries that age badly regardless of odometer, so a low price
# reflects a worn-out pack, not a bargain. The 1st-gen Nissan Leaf (2011-2017)
# is the canonical case: passive air-cooled cells, no thermal management, heavy
# capacity loss with age/heat — a cheap old Leaf is cheap for that reason.
# Keyed case-insensitively by model -> last model year considered degraded.
BATTERY_DEGRADATION_THROUGH = {"leaf": 2017}


def known_battery_degradation(make: str, model: str, year: int) -> bool:
    cutoff = BATTERY_DEGRADATION_THROUGH.get((model or "").strip().lower())
    return cutoff is not None and year <= cutoff


def iccu_campaigns(recalls: list[dict]) -> list[str]:
    """From a NHTSA recallsByVehicle result list, return campaign numbers that
    match the ICCU failure mode (by known campaign id or component/summary)."""
    hits: list[str] = []
    for c in recalls or []:
        camp = (c.get("NHTSACampaignNumber") or c.get("campaignNumber") or "").strip()
        blob = " ".join(str(c.get(k) or "") for k in
                        ("Component", "component", "Summary", "summary")).lower()
        if camp in _ICCU_CAMPAIGNS or any(s in blob for s in _ICCU_SIGNALS):
            if camp and camp not in hits:
                hits.append(camp)
    return hits
