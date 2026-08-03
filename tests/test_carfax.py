"""Carfax tiering and digest-gate logic."""
from cardeals.run import _is_clean_carfax, _is_good_pick, _carfax_label
from cardeals.score import Scored


def _s(title_status, one_owner, flags=None):
    return Scored(
        listing_id="x", make="BMW", model="i4", year=2023, trim="eDrive40 GC",
        mileage=20000, price=30000, predicted=33000, deal_score=-2.0,
        discount_pct=9.0, city="C", state="MA", source="marketcheck", url="u",
        method="hedonic", flags=flags or [], title_status=title_status,
        one_owner=one_owner)


def test_tier1_is_single_owner_and_not_branded():
    # carfax_clean_title is a sparse positive flag; title None just means
    # unconfirmed, so a single-owner unconfirmed-title car is still Tier 1.
    assert _is_clean_carfax(_s(None, True))            # 1 owner, unconfirmed title
    assert _is_clean_carfax(_s("clean", True))         # 1 owner, confirmed clean
    assert not _is_clean_carfax(_s(None, False))       # not confirmed 1 owner
    assert not _is_clean_carfax(_s(None, None))        # owner unknown
    assert not _is_clean_carfax(_s("salvage", True))   # branded, excluded


def test_good_pick_excludes_beater_flags_even_if_tier1():
    # Single owner but worn-out battery -> not a digest pick.
    assert not _is_good_pick(_s(None, True, ["battery-warranty-exhausted"]))
    assert _is_good_pick(_s(None, True, []))


def test_carfax_label_readable():
    assert "✅" in _carfax_label(_s(None, True))
    assert "clean title ✓" in _carfax_label(_s("clean", True))
    assert "multiple/unconfirmed" in _carfax_label(_s(None, False))
    assert "SALVAGE TITLE" in _carfax_label(_s("salvage", True))
    assert "unknown" in _carfax_label(_s(None, None))
