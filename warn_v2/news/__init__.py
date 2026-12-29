"""News about the companies behind recent notices (``warn-v2 fetch-news``).

Two sources: the company's own newsroom (site.py) and GDELT, an open index of
online news (gdelt.py). Not Google News: its RSS feed allows personal,
non-commercial use only, and its robots.txt disallows the feed. Notice pages
link to a Google News search instead.

We store a headline, a link, a date and a topic, never the article's text.
"""
