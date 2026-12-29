"""News about the companies behind recent notices (``warn-v2 fetch-news``
and ``warn-v2 scan-headlines``).

Three sources: the company's own newsroom (site.py), its reports to the SEC
(sec.py) and GDELT's open lists of online news (archive.py, scan.py). Not Google News:
its RSS feed is only for personal, non-commercial use in a feed reader, and its
robots.txt disallows the feed. Notice pages link to a Google News search instead.

We store a headline, a link, a date and a topic, never the article's text.
"""
