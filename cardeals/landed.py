"""Landed cost.

Sticker price is the wrong ranking key for a nationwide search. A car in
Phoenix asking $2,200 under a comparable Boston car loses to the Boston car
after $1,450 of transport. Rank on the number you write checks for.

Every figure below is an approximation from published rate ranges, not a live
quote. Treat the output as a filter, then pull real quotes on the shortlist.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import asin, cos, radians, sin, sqrt

# Approximate population-weighted centroids, used when a listing lacks lat/lon.
STATE_CENTROID = {
    "AL": (32.8, -86.8), "AK": (61.4, -152.4), "AZ": (33.7, -111.4),
    "AR": (34.9, -92.4), "CA": (36.1, -119.7), "CO": (39.1, -105.3),
    "CT": (41.6, -72.8), "DE": (39.3, -75.5), "DC": (38.9, -77.0),
    "FL": (27.8, -81.7), "GA": (33.0, -83.6), "HI": (21.1, -157.5),
    "ID": (44.2, -114.5), "IL": (40.3, -89.0), "IN": (39.8, -86.3),
    "IA": (42.0, -93.2), "KS": (38.5, -96.7), "KY": (37.7, -84.7),
    "LA": (31.2, -91.9), "ME": (44.7, -69.4), "MD": (39.1, -76.8),
    "MA": (42.2, -71.5), "MI": (43.3, -84.5), "MN": (45.7, -93.9),
    "MS": (32.7, -89.7), "MO": (38.5, -92.3), "MT": (46.9, -110.5),
    "NE": (41.1, -98.3), "NV": (38.3, -117.1), "NH": (43.5, -71.6),
    "NJ": (40.3, -74.5), "NM": (34.8, -106.2), "NY": (42.2, -74.9),
    "NC": (35.6, -79.8), "ND": (47.5, -99.8), "OH": (40.4, -82.8),
    "OK": (35.6, -96.9), "OR": (44.6, -122.1), "PA": (40.6, -77.2),
    "RI": (41.7, -71.5), "SC": (33.9, -80.9), "SD": (44.3, -99.4),
    "TN": (35.7, -86.7), "TX": (31.1, -97.6), "UT": (40.2, -111.9),
    "VT": (44.0, -72.7), "VA": (37.8, -78.2), "WA": (47.4, -121.5),
    "WV": (38.5, -80.9), "WI": (44.3, -89.6), "WY": (42.8, -107.3),
}

# Median advertised doc fee by state. States with a statutory cap use the cap.
DOC_FEE = {
    "CA": 85, "NY": 175, "MA": 500, "IL": 350, "FL": 900, "TX": 200,
    "GA": 700, "NJ": 400, "PA": 450, "OH": 275, "NC": 700, "AZ": 500,
    "WA": 200, "CO": 700, "MI": 260, "TN": 600, "VA": 800, "MD": 500,
}
DEFAULT_DOC_FEE = 500

# Verified current 2026-07 against mass.gov RMV fee schedule:
#   Use/sales tax 6.25% (assessed at registration on purchase price, credit for
#     tax paid to another state up to the MA rate).
#   Certificate of Title: $75.  Passenger registration: $60 (two-year term).
# Source: https://www.mass.gov/info-details/massachusetts-registry-of-motor-vehicles-fees
MA_SALES_TAX = 0.0625
MA_TITLE_FEE = 75
MA_REG_FEE = 60
PPI_REMOTE = 250          # third-party pre-purchase inspection, out of state
NO_SALES_TAX_STATES = {"NH", "OR", "MT", "DE", "AK"}

HOME_LATLON = (42.3318, -71.1212)  # Brookline


def haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 7917.5 * asin(sqrt(h))


def shipping_estimate(miles: float, enclosed: bool = False) -> int:
    """Open-transport rates fall as distance rises. Brackets below sit inside
    published broker ranges. Actual quotes swing 30% on season and lane
    density, so verify before committing."""
    if miles <= 0:
        return 0
    if miles < 200:
        rate = 1.90
    elif miles < 500:
        rate = 0.95
    elif miles < 1000:
        rate = 0.72
    elif miles < 1500:
        rate = 0.58
    else:
        rate = 0.48
    base = max(miles * rate, 350)
    return int(round(base * (1.5 if enclosed else 1.0)))


@dataclass
class LandedCost:
    asking: int
    doc_fee: int
    shipping: int
    inspection: int
    sales_tax: int
    title_reg: int
    total: int
    distance_mi: int
    premium_over_asking: int

    def __str__(self) -> str:
        return (
            f"${self.total:,} landed (ask ${self.asking:,} "
            f"+${self.premium_over_asking:,} | {self.distance_mi:,} mi)"
        )


def landed_cost(price: int, state: str | None, lat: float | None = None,
                lon: float | None = None, seller_type: str | None = None,
                enclosed: bool = False, self_pickup: bool = False) -> LandedCost:
    """Total spend to park the car in your driveway with MA plates.

    Massachusetts assesses use tax on the purchase price at registration and
    credits sales tax already paid to another state, up to the MA rate. Net
    effect for a Massachusetts buyer: 6.25% regardless of where you buy, so
    the model applies MA rate once and skips origin-state sales tax.
    """
    origin = (lat, lon) if lat and lon else STATE_CENTROID.get((state or "").upper())
    distance = haversine_miles(HOME_LATLON, origin) * 1.18 if origin else 0.0
    # 1.18 converts great-circle distance to approximate road miles.

    # Under 250 miles you drive it home, so freight drops out and a train or
    # one-way rental replaces it.
    drive_home = self_pickup or distance < 250
    ship = int(round(distance * 0.35 + 60)) if drive_home else \
        shipping_estimate(distance, enclosed)
    doc = 0 if (seller_type or "").lower() in ("private", "fsbo") \
        else DOC_FEE.get((state or "").upper(), DEFAULT_DOC_FEE)
    inspect = PPI_REMOTE if distance > 150 else 0
    tax = int(round(price * MA_SALES_TAX))
    titlereg = MA_TITLE_FEE + MA_REG_FEE

    total = price + doc + ship + inspect + tax + titlereg
    return LandedCost(
        asking=price, doc_fee=doc, shipping=ship, inspection=inspect,
        sales_tax=tax, title_reg=titlereg, total=total,
        distance_mi=int(round(distance)),
        premium_over_asking=total - price,
    )


def rank_by_landed(listings: list[dict]) -> list[tuple[dict, LandedCost]]:
    """Re-rank scored listings on total spend rather than sticker."""
    pairs = [
        (l, landed_cost(l["price"], l.get("state"), l.get("lat"), l.get("lon"),
                        l.get("seller_type")))
        for l in listings
    ]
    pairs.sort(key=lambda p: p[1].total)
    return pairs
