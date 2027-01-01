CHECK: PA (Pennsylvania), loading older months

Some employer names aren't employers:

    2023-04.html   10 rows   "05/05 – 20 Employees"
    2023-08.html   12 rows   "Ending:  April 15, 2024", "Ending:  December 30, 2023"

The files in incident/ are two of the state's own monthly pages. The loader calls
parse_pa_month() from warn_v2/scrapers/states/pa.py with each one:

    parse_pa_month(json.dumps({"month": 4, "html": page}).encode(), 2023)
