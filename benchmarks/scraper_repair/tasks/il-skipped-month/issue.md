The Illinois (IL) scraper reports success every night, but it has not picked up
the newest monthly report. November 2026 is on the state's page; the scraper
still downloads October.

`incident/` holds the landing page and the saved reports. There is no network
here; use `incident/replay.py` to run `fetch()` against the saved responses (its
docstring shows how). In the saved responses, an older report stands in for
October's.

Fix the IL scraper so that `fetch()` returns the newest monthly report. The state
changes how it writes the file names from month to month, so the earlier ways
must keep working.
