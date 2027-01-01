The Utah (UT) scraper only collects this year's notices.

`incident/source.html` is the state's page. It lists notices for several years,
but `parse()` returns only the current year's.

Fix the UT scraper so that `parse()` returns every notice on the page. A few of
the older dates were typed by hand and contain typos. Keep those notices too,
with the date that was evidently meant (the right year and month matter; for an
impossible day, the nearest real day is fine).
