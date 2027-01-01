"""Which county shares are verified well enough to post (warn_v2.social.county_share)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from warn_v2.db.models import CountyEmployment, Location, Notice
from warn_v2.geo import city_centroids, geocoder, zip_centroids
from warn_v2.social import format
from warn_v2.social.county_share import postable_share

# Hillsdale and ZIP 61257 are in Rock Island County, 60601 in Chicago.
ROCK_ISLAND, COOK = "Rock Island County", "Cook County"
JOBS = 69_000


@pytest.fixture(autouse=True)
def census(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stands in for the Census geocoder: answers by point or street address,
    else Rock Island. Seeds the place tables too: other tests leave them empty,
    which failed three of these on main after #575."""
    monkeypatch.setattr(city_centroids, "_cache", {"IL|hillsdale": (41.61, -90.17)})
    monkeypatch.setattr(
        zip_centroids, "_cache", {"61257": (41.59, -90.18), "60601": (41.89, -87.62)})
    answers: dict = {}
    monkeypatch.setattr(
        geocoder, "county_from_coords",
        lambda lat, lon, state: answers.get((lat, lon), ROCK_ISLAND),
    )
    monkeypatch.setattr(
        geocoder, "_census_geocode",
        lambda street, *a: answers.get(street, (Decimal(41), Decimal(-90), ROCK_ISLAND)),
    )
    return answers


@pytest.fixture
def share(db):
    db.add(CountyEmployment(
        county_key="IL|rock island", year=2025, employment=JOBS))
    db.commit()
    return lambda notice: postable_share(db, notice)


def _notice(count: int = 2_500, *, address: str | None = None, **loc) -> Notice:
    where = {"state": "IL", "city": "Hillsdale", "zip": "61257", "county": "Rock Island", **loc}
    return Notice(
        notice_id="n1", state="IL", employer="Tyson Foods", notice_date=date(2026, 8, 13),
        layoff_count=count, county_employment=JOBS, county_employment_year=2025,
        address=address, location=Location(**where),
    )


def test_verified_share_is_posted(share):
    pct = share(_notice())
    assert pct == pytest.approx(3.6232)
    text = format.render_post(_notice(), county_share=pct)
    assert "• Workers affected: 2,500\n• Share of jobs in the county: 3.6%\n" in text
    assert "Share of jobs in the county" not in format.render_post(_notice())
    assert share(_notice(zip=None))
    assert share(_notice(address="1 Main St"))


def test_share_gives_way_to_the_employer_name():
    """The limit is met by dropping the share, not by cutting the employer."""
    n = _notice()
    n.employer = "X" * (format.MAX_POST_CHARS - len(format.render_post(n)) + len(n.employer))
    assert format.render_post(n, county_share=3.6) == format.render_post(n)
    assert n.employer in format.render_post(n, county_share=3.6)


def test_zip_in_another_county_is_not_posted(share, census):
    """A head office's ZIP on the filing: one of the two places is wrong."""
    census[zip_centroids.lookup_decimal("60601")] = COOK
    assert share(_notice(zip="60601")) is None


def test_street_address_in_another_county_is_not_posted(share, census):
    census["1 Wacker Dr"] = (Decimal("41.88"), Decimal("-87.63"), COOK)
    assert share(_notice(address="1 Wacker Dr")) is None
    census["1 Elsewhere St"] = (Decimal(40), Decimal(-80), None)  # in another state
    assert share(_notice(address="1 Elsewhere St")) is None


def test_unmatched_address_leaves_it_to_the_city_and_zip(share, census):
    census["2023\nLest"] = None  # stray filing text, as stored for some notices
    assert share(_notice(address="2023\nLest"))
    census[zip_centroids.lookup_decimal("60601")] = COOK
    assert share(_notice(address="2023\nLest", zip="60601")) is None


def test_street_address_in_the_county_outweighs_the_zip(share, census):
    """Tyson in Lexington, NE: the plant's address with an Arkansas ZIP."""
    census[zip_centroids.lookup_decimal("60601")] = COOK
    assert share(_notice(address="1 Main St", zip="60601"))
    assert share(_notice(address="1 Main St", city="Nowhereville")) is None


def test_failed_lookup_is_not_posted(share, monkeypatch):
    monkeypatch.setattr(geocoder, "county_from_coords", lambda *a: None)
    assert share(_notice()) is None


@pytest.mark.parametrize("loc", [
    {"city": None},  # the county may have come from the ZIP
    {"city": "Nowhereville"},  # not in the places table
    {"zip": "00000"},
    {"county": None},
    {"county": "Rock Island (and other counties)"},
])
def test_unverifiable_county_is_not_posted(share, loc):
    assert share(_notice(**loc)) is None


def test_county_type_in_parentheses_is_fine(share):
    assert share(_notice(county="Rock Island (county)"))


def test_share_of_a_since_corrected_county_is_not_posted(share):
    """The stored job count is refreshed only after the next scrape."""
    n = _notice()
    n.county_employment = 20_000
    assert share(n) is None


def test_small_implausible_and_dated_shares_are_not_posted(share):
    assert share(_notice(600)) is None  # 0.9%
    assert share(_notice(20_000)) is None  # 29%
    old = _notice()
    old.county_employment_year = 2023
    assert share(old) is None
    unmatched = _notice()
    unmatched.county_employment = unmatched.county_employment_year = None
    assert share(unmatched) is None
