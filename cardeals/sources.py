"""Listing source adapters.

Each adapter returns a list of `Listing`. Add a source by writing a function
with the same shape and registering it in SOURCES at the bottom.

Live status (verified 2026-07 against the real APIs):
  marketcheck  - commercial REST API, self-serve key at developers.marketcheck.com.
                 Base host api.marketcheck.com. The ONLY live source. Plan quota
                 is per-call (1 search page = 1 unit); headers report
                 ratelimit-limit (per second) and quota-limit/quota-remaining
                 (per month). Broad US dealer coverage incl. Tesla and Hyundai.
  tesla        - REMOVED. The undocumented inventory endpoint now returns
                 403 Access Denied (Akamai edge). Model 3 coverage comes from
                 MarketCheck instead (8k+ used Model 3 nationwide).
  ebay         - REMOVED. The Browse adapter was a stub that emitted
                 make="", model="", year=0 and polluted the comp set, and it
                 needs OAuth app credentials we do not have. MarketCheck covers
                 the same shipped/dealer inventory with clean build data.

The MarketCheck field mapping was reconciled against live JSON. Notably:
  * The real trim lives in build.version ("eDrive40", "Long Range"), NOT
    build.trim, which is coarse garbage ("Base", "35", "Long Range").
  * inventory_type is always "used" — it is a car_type, not a title status.
    Title signal comes from carfax_clean_title (bool|null) plus keyword
    scanning of the listing heading for branded/salvage/flood/lemon.
  * dealer.latitude/longitude arrive as strings and need float coercion.
  * price/miles can be null.
"""

from __future__ import annotations

import os
import time
from typing import Any

import requests

from .store import Listing

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
TIMEOUT = 30

MC_URL = "https://api.marketcheck.com/v2/search/car/active"

# Words in a listing heading that signal a branded/impaired title. MarketCheck's
# active-search endpoint does not expose an explicit title-brand field, so the
# heading text is the most reliable branded-title signal available here.
_TITLE_BRAND_WORDS = ("salvage", "rebuilt", "rebuild", "flood", "lemon",
                      "branded", "junk", "dismantled", "prior wreck")


def _get(url: str, **kwargs: Any) -> dict:
    headers = kwargs.pop("headers", {})
    headers.setdefault("User-Agent", UA)
    resp = requests.get(url, headers=headers, timeout=TIMEOUT, **kwargs)
    resp.raise_for_status()
    return resp.json()


def _to_float(v: Any) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _to_int(v: Any) -> int | None:
    if v in (None, ""):
        return None
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def _title_status(listing: dict) -> str | None:
    """Best-effort title status from a MarketCheck listing.

    Priority: explicit branded keywords in the heading > carfax_clean_title.
    carfax_clean_title == False is NOT treated as branded (it only means the
    clean-title flag was not confirmed), so we return None there to avoid
    false 'branded' flags. None stays None (unknown)."""
    heading = (listing.get("heading") or "").lower()
    for w in _TITLE_BRAND_WORDS:
        if w in heading:
            return "rebuilt" if w == "rebuild" else w
    clean = listing.get("carfax_clean_title")
    if clean is True:
        return "clean"
    return None


def _pick_trim(build: dict) -> str | None:
    """The real trim is build.version. build.trim is coarse ('Base', '35').
    Fall back to build.trim, then to None (VIN decode canonicalizes later)."""
    version = (build.get("version") or "").strip()
    if version and version not in ("-", "--"):
        return version
    trim = (build.get("trim") or "").strip()
    if trim and trim.lower() != "base" and trim not in ("-", "--"):
        return trim
    return None


def parse_mc_listing(r: dict, make_hint: str | None = None,
                     model_hint: str | None = None) -> Listing | None:
    """Convert one MarketCheck listing dict into a Listing. Returns None if the
    row lacks a usable price or year. Pure function — driven by test fixtures."""
    build = r.get("build") or {}
    dealer = r.get("dealer") or {}
    price = _to_int(r.get("price"))
    year = _to_int(build.get("year"))
    if not price or not year:
        return None
    return Listing(
        source="marketcheck",
        source_id=str(r.get("id")),
        vin=r.get("vin"),
        make=(build.get("make") or make_hint or "").strip(),
        model=(build.get("model") or model_hint or "").strip(),
        trim=_pick_trim(build),
        year=year,
        mileage=_to_int(r.get("miles")),
        price=price,
        city=dealer.get("city"),
        state=dealer.get("state"),
        lat=_to_float(dealer.get("latitude")),
        lon=_to_float(dealer.get("longitude")),
        seller_type=r.get("seller_type"),
        title_status=_title_status(r),
        one_owner=r.get("carfax_1_owner") if isinstance(r.get("carfax_1_owner"), bool) else None,
        url=r.get("vdp_url"),
        raw=r,
    )


def _mc_search(params: dict, page_size: int, max_pages: int,
               make_hint: str | None, model_hint: str | None) -> list[Listing]:
    if not params.get("api_key"):
        raise RuntimeError("Set MARKETCHECK_API_KEY")
    out: list[Listing] = []
    for page in range(max_pages):
        p = {**params, "start": page * page_size, "rows": page_size}
        data = _get(MC_URL, params=p)
        rows = data.get("listings") or []
        if not rows:
            break
        for r in rows:
            lst = parse_mc_listing(r, make_hint, model_hint)
            if lst is not None:
                out.append(lst)
        num_found = data.get("num_found") or 0
        if (page + 1) * page_size >= num_found:
            break
        time.sleep(0.3)  # stay under the per-second ratelimit
    return out


def fetch_marketcheck(make: str, model: str, max_price: int = 45000,
                      trim: str | None = None, min_year: int | None = None,
                      api_key: str | None = None, page_size: int = 50,
                      max_pages: int = 4) -> list[Listing]:
    """Nationwide used listings for one make/model, cheapest first.

    min_year filters at the API (year_range) rather than client-side: results
    are sorted cheapest-first, so without a server-side year floor the pages
    fill with old cheap cars and never reach newer ones we actually want.

    trim is intentionally NOT sent to the API by default: MarketCheck's trim
    filter keys off build.trim ('Base'), which cannot distinguish eDrive40 from
    eDrive35. We collect all trims and let the VIN decoder canonicalize, so the
    regression gets clean trim dummies. Pass trim only for a deliberate filter.
    """
    key = api_key or os.environ.get("MARKETCHECK_API_KEY")
    if not key:
        raise RuntimeError("Set MARKETCHECK_API_KEY")
    params = {
        "api_key": key,
        "make": make,
        "model": model,
        "car_type": "used",
        "price_range": f"0-{max_price}",
        "country": "US",
        "sort_by": "price",
        "sort_order": "asc",
    }
    if min_year:
        params["year_range"] = f"{min_year}-2030"
    if trim:
        params["trim"] = trim
    return _mc_search(params, page_size, max_pages, make, model)


def fetch_marketcheck_ev(min_price: int = 10000, max_price: int = 40000,
                         min_year: int | None = None, api_key: str | None = None,
                         page_size: int = 50, max_pages: int = 6,
                         sort_order: str = "asc") -> list[Listing]:
    """Discovery mode: used battery-electric vehicles priced in [min_price,
    max_price], nationwide, regardless of make. Filters by fuel_type rather than
    an enumerated make list so we don't miss models we forgot to enumerate.

    min_price keeps quota off sub-$10k beaters (old degraded Leafs etc.) that
    are cheap for a reason, not deals — discovery is for plausibly-good outliers.
    fuel_type is verified against the live API (build.fuel_type == 'Electric').
    """
    key = api_key or os.environ.get("MARKETCHECK_API_KEY")
    if not key:
        raise RuntimeError("Set MARKETCHECK_API_KEY")
    params = {
        "api_key": key,
        "fuel_type": "Electric",
        "car_type": "used",
        "price_range": f"{min_price}-{max_price}",
        "country": "US",
        "sort_by": "price",
        "sort_order": sort_order,
    }
    if min_year:
        params["year_range"] = f"{min_year}-2030"
    return _mc_search(params, page_size, max_pages, None, None)


SOURCES = {
    "marketcheck": fetch_marketcheck,
    "marketcheck_ev": fetch_marketcheck_ev,
}
