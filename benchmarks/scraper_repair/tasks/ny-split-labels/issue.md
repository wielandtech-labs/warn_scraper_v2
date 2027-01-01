CHECK: NY (New York), loading older notices

incident/details-2771.html is one notice's page on the state's old site, as the
Wayback Machine saved it. The loader calls

    parse_ny_detail(raw, "https://web.archive.org/web/20110102052247id_/http://www.labor.ny.gov/app/warn/details.asp?id=2771")

from warn_v2/scrapers/states/ny.py. It returned no row for this page. Other pages
from the same site load.
