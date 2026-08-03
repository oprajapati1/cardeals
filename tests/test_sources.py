"""Parser regression tests for the MarketCheck adapter, driven by recorded
fixture JSON so they never touch the live API.

The fixture rows are real-shaped (captured from live responses) plus two edge
cases: a branded-title heading and a price-less row. If the MarketCheck JSON
shape drifts, these assertions fail instead of the parser silently mislabeling
cars in production.
"""
import json
from pathlib import Path

from cardeals.sources import parse_mc_listing

FIXTURE = Path(__file__).parent / "fixtures" / "marketcheck_sample.json"
ROWS = json.loads(FIXTURE.read_text())["listings"]
BY_ID = {r["id"]: r for r in ROWS}


def _parse(row_id):
    return parse_mc_listing(BY_ID[row_id])


def test_trim_comes_from_version_not_coarse_trim():
    # build.trim is 'Base'/'35'; the real trim is build.version.
    edrive40 = _parse("WBY73AW06NFM60821-aa11-bb22")
    edrive35 = _parse("WBY43AW05PFP63045-93fdf9fc-9c80")
    assert edrive40.trim == "eDrive40"
    assert edrive35.trim == "eDrive35"
    # The two must be distinguishable — the whole point of the fix.
    assert edrive40.trim != edrive35.trim


def test_make_model_year_populated():
    l = _parse("KM8KM4AE1NU069922-ee55-ff66")
    assert (l.make, l.model, l.year) == ("Hyundai", "Ioniq 5", 2022)


def test_latlon_coerced_to_float():
    l = _parse("WBY43AW05PFP63045-93fdf9fc-9c80")
    assert isinstance(l.lat, float) and isinstance(l.lon, float)
    assert abs(l.lat - 34.159574) < 1e-6


def test_null_miles_survives_as_none():
    l = _parse("5YJ3E1EB8KF493624-cc33-dd44")
    assert l.mileage is None
    assert l.price == 6900


def test_clean_title_from_carfax_flag():
    l = _parse("WBY43AW05PFP63045-93fdf9fc-9c80")
    assert l.title_status == "clean"


def test_unconfirmed_carfax_is_not_branded():
    # carfax_clean_title == False must NOT become a branded flag.
    l = _parse("WBY73AW06NFM60821-aa11-bb22")
    assert l.title_status is None


def test_null_carfax_is_unknown():
    l = _parse("KM8KM4AE1NU069922-ee55-ff66")
    assert l.title_status is None


def test_branded_title_detected_from_heading():
    l = _parse("SALVAGE0000000001-gg77-hh88")
    assert l.title_status == "salvage"


def test_priceless_row_dropped():
    assert _parse("NOPRICE00000000001-ii99-jj00") is None


def test_one_owner_parsed_as_bool():
    # carfax_1_owner: false in the fixture -> one_owner is False (not None).
    l = _parse("WBY43AW05PFP63045-93fdf9fc-9c80")
    assert l.one_owner is False
    # A row without the field -> None (unknown), never a crash.
    assert _parse("KM8KM4AE1NU069922-ee55-ff66").one_owner is None


def test_source_and_id_stable():
    l = _parse("WBY43AW05PFP63045-93fdf9fc-9c80")
    assert l.source == "marketcheck"
    assert l.source_id == "WBY43AW05PFP63045-93fdf9fc-9c80"
    # listing_id is a stable hash of (source, source_id)
    assert l.listing_id == _parse("WBY43AW05PFP63045-93fdf9fc-9c80").listing_id
