"""Whether a notice's share of county jobs is solid enough for a public post.

A post can't be corrected once it is out, and the usual way for the share to be
badly wrong is a wrong county: a filing that carries the head office's ZIP code,
or a Virginia city and county sharing a name. So, as with the industry label
(warn_v2.companies.naics.industry_trusted), it is posted only when verified, and
left out otherwise. The website shows every share.
"""
from __future__ import annotations

import logging
import re

from sqlalchemy.orm import Session

from warn_v2.db.models import Notice
from warn_v2.geo import city_centroids, county_employment, geocoder, zip_centroids
from warn_v2.geo.county_employment import normalize_key

log = logging.getLogger(__name__)

# Below this the line says nothing ("0.02% of county jobs").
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
    """True when the filing's city and ZIP lie in its county, by the Census geocoder,
    and its street address isn't in another one.

    The city is required: the ZIP is sometimes the head office's, and the stored
    county may itself have been derived from it. A city or ZIP that can't be
    looked up fails the check. An address that can't doesn't: about a third of
    the big notices have one the geocoder doesn't know, often not an address at
    all but stray text from the filing.
    """
    loc = notice.location
    if loc is None or not loc.city or not loc.county or _QUALIFIED_COUNTY.search(loc.county):
        return False
    expected = normalize_key(loc.state, loc.county)

    def in_county(name: str | None) -> bool:
        return name is not None and normalize_key(loc.state, name) == expected

    points = [city_centroids.lookup_decimal(loc.state, loc.city)]
    if loc.zip:
        points.append(zip_centroids.lookup_decimal(loc.zip))
    if not all(p and in_county(geocoder.county_from_coords(*p, loc.state)) for p in points):
        return False
    # The notice's own address: loc's coordinates are shared by every notice in
    # that city and ZIP, and come from whichever address was geocoded first.
    if not notice.address:
        return True
    hit = geocoder._census_geocode(notice.address, loc.city, loc.state, loc.zip)
    return hit is None or in_county(hit[2])


def postable_share(db: Session, notice: Notice) -> float | None:
    """The share of county jobs to post, or None to leave it out."""
    pct, filed, loc = notice.county_impact_pct, notice.notice_date, notice.location
    base = notice.county_employment, notice.county_employment_year
    if pct is None or pct < MIN_SHARE_PCT or filed is None or base[1] is None or loc is None:
        return None
    if pct > MAX_SHARE_PCT:
        reason = "implausibly large"
    elif abs(filed.year - base[1]) > MAX_BASE_AGE_YEARS:
        reason = "job count too old"
    elif not county_verified(notice):
        reason = "county not verified"
    elif base != county_employment.load(db).lookup(
        normalize_key(loc.state, loc.county), county_employment.base_year(filed.year)
    ):
        # Changed since pipeline.county_impact last stored it.
        reason = "job count is for another county or year"
    else:
        return pct
    log.info("county share %.1f%% of %s left out: %s", pct, notice.notice_id, reason)
    return None
