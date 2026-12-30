"""Whether a notice's share of jobs in the county is solid enough for a public post.

A post can't be corrected once it is out, and the usual way for the share to be
badly wrong is a wrong county: a filing that carries the head office's ZIP code,
or a Virginia city and county sharing a name. So, as with the industry label
(warn_v2.companies.naics.industry_trusted), it is posted only when verified, and
left out otherwise. The website shows every share.
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal

from sqlalchemy.orm import Session

from warn_v2.db.models import Notice
from warn_v2.geo import city_centroids, county_employment, geocoder, zip_centroids
from warn_v2.geo.county_employment import normalize_key

log = logging.getLogger(__name__)

# Below this the line says nothing ("0.02% of jobs in the county").
MIN_SHARE_PCT = 1.0
# One notice has passed this 13 times in 37 years (2026-12), and several of
# those covered many sites or had the wrong county, which no check here can see.
MAX_SHARE_PCT = 25.0
# The job count may be at most this many years older than the notice: the year
# before, or the one before that until BLS publishes it.
MAX_BASE_AGE_YEARS = 2
# "Cook (and other counties)": the count isn't one county's, but normalize_key
# drops the parenthetical. Only a legal type ("St. Louis (county)") is harmless.
_QUALIFIED_COUNTY = re.compile(r"\((?!\s*(county|city|parish|borough)\s*\))", re.IGNORECASE)


def county_verified(notice: Notice) -> bool:
    """True when the filing's city lies in its county, by the Census geocoder,
    and so does its street address or, without a usable one, its ZIP.

    The city is required: the ZIP is sometimes the head office's, and the stored
    county may itself have been derived from it. A city or ZIP that can't be
    looked up fails the check. An address the geocoder knows settles it, ZIP or
    no ZIP. One it doesn't is ignored: about a third of the big notices have
    one, often not an address at all but stray text from the filing.
    """
    loc = notice.location
    if loc is None or not loc.city or not loc.county or _QUALIFIED_COUNTY.search(loc.county):
        return False
    expected = normalize_key(loc.state, loc.county)

    def in_county(name: str | None) -> bool:
        return name is not None and normalize_key(loc.state, name) == expected

    def point_in_county(point: tuple[Decimal, Decimal] | None) -> bool:
        return point is not None and in_county(geocoder.county_from_coords(*point, loc.state))

    if not point_in_county(city_centroids.lookup_decimal(loc.state, loc.city)):
        return False
    # The notice's own address: loc's coordinates are shared by every notice in
    # that city and ZIP, and come from whichever address was geocoded first.
    if notice.address:
        hit = geocoder._census_geocode(notice.address, loc.city, loc.state, loc.zip)
        if hit is not None:
            return in_county(hit[2])
    return not loc.zip or point_in_county(zip_centroids.lookup_decimal(loc.zip))


def share_doubt(db: Session, notice: Notice) -> str | None:
    """Why the notice's share of jobs in the county can't be vouched for, or None."""
    filed, loc = notice.notice_date, notice.location
    base = notice.county_employment, notice.county_employment_year
    if filed is None or base[1] is None or loc is None:
        return "no date, county or job count"
    if abs(filed.year - base[1]) > MAX_BASE_AGE_YEARS:
        return "job count too old"
    if not county_verified(notice):
        return "county not verified"
    if base != county_employment.load(db).lookup(
        normalize_key(loc.state, loc.county), county_employment.base_year(filed.year)
    ):
        # Changed since pipeline.county_impact last stored it.
        return "job count is for another county or year"
    return None


def postable_share(db: Session, notice: Notice) -> float | None:
    """The share of jobs in the county to post, or None to leave it out."""
    pct = notice.county_impact_pct
    if pct is None or pct < MIN_SHARE_PCT:
        return None
    reason = "implausibly large" if pct > MAX_SHARE_PCT else share_doubt(db, notice)
    if reason is None:
        return pct
    log.info("county share %.1f%% of %s left out: %s", pct, notice.notice_id, reason)
    return None
