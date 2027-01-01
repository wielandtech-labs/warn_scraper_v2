SILENT: MN (Minnesota)

    VALIDATE ok=True newest_notice=2026-04-23

Every nightly run succeeds, but the state has sent no new notice for longer than
is normal for it.

The state's list of notices is at https://mn.gov/deed/business/layoff-resources/.
incident/layoff-resources.html is that page as a browser gets it. The site turns
plain httpx away, so there are no saved responses to replay, and a working fetch()
can't be checked here. parse() can: it will be given the page's bytes.
