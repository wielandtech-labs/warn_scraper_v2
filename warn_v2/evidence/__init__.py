"""Prose that says why a layoff happened: what was reported, and where.

Counts and totals are not in here; they come from ``warn_v2.api.query_tools``.
Headlines are searched where they are (``company_articles``). Longer texts are
cut into passages in ``evidence_passages`` (filings.py). News articles are never
among them: see ``warn_v2.news``. Both also get a vector, for search by meaning
(vectors.py).
"""
