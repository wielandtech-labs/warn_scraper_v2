"""Questions in plain words, answered from our data with links to the sources.

``provider`` picks the company that runs the model, ``budget`` keeps the daily
spending limit and the record of use, ``tools`` is what the model can look up,
and ``answer`` puts them together.
"""

# The API and this package import each other. Starting with the API always works.
import warn_v2.api  # noqa: F401
