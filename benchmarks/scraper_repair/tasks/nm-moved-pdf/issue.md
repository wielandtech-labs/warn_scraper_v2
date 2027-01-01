The New Mexico (NM) scraper reports success every night, but no new notices have
arrived for months, and the state has published several.

The state moved this year's PDF to another address. The old address still
answers with an out-of-date copy, so nothing fails.

`incident/` holds the landing page and both PDFs. There is no network here; use
`incident/replay.py` to run `fetch()` against the saved responses (its docstring
shows how).

Fix the NM scraper so that `fetch()` returns the current year's PDF, found
through the state's landing page rather than a fixed address, so that the next
move doesn't break it again. After a fetch, `source_url` on the parsed rows must
be the address the PDF really came from. If the landing page links no usable
PDF, `fetch()` must raise `ScrapeFailed`.
