from pathlib import Path

import pytest

import warn_v2
from warn_v2.scrapers.base import ScrapeFailed
from warn_v2.scrapers.registry import get_scraper

from .replay import replay

SITE = "https://mdes.ms.gov/"
PDF = "media/502986/warn-py2025-qtr-3-jan-mar-2026.pdf"
REPORT = (Path(warn_v2.__file__).parent / "scrapers/fixtures/ms/sample.pdf").read_bytes()
LANDING = b'<html><body><a href="/%s">WARN PY2025 Qtr 3 Jan-Mar 2026</a></body></html>'


def test_an_outage_is_the_sites_failure() -> None:
    with replay(), pytest.raises(ScrapeFailed):
        get_scraper("MS").fetch()


def test_other_pages_in_place_of_the_report() -> None:
    # Not in the agent's copy: the landing page works, the file doesn't.
    landing = {SITE + "information-center/warn-information/": LANDING % PDF.encode()}
    down = b"<!DOCTYPE html><html><body><h1>Scheduled maintenance</h1></body></html>"
    with replay({**landing, SITE + "*": down}), pytest.raises(ScrapeFailed):
        get_scraper("MS").fetch()
    # A healthy site still works.
    with replay({**landing, SITE + PDF: REPORT}):
        assert get_scraper("MS").parse(get_scraper("MS").fetch())
