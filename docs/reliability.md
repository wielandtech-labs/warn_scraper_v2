# Reliability targets

Three targets, each over the last 28 days, shown with their current values on
[warnindex.com/status](https://warnindex.com/status) and at `/api/reliability`.
The code is `warn_v2/observability/reliability.py`.

| Target | What counts | Value on 2027-01-02 |
|---|---|---|
| 99.9% of requests succeed | Every request to the site or API that Traefik passed to us and that wasn't answered with a 5xx. A pod that is down shows up as 502s. Requests that never reach Traefik (an outage of the house's line or of the front-end server) don't. | 99.98% |
| 95% of requests take at most 1 second | The same requests, timed by Traefik. Downloads and questions to the language model are included. | 95.99% |
| States are checked within 26 hours, 95% of the time | For each state we collect, the share of time in which its last successful check was less than 26 hours old, then the average over the states. | 97.3% |

**Why checks and not "hours until a notice appears".** Sources give a notice's
date, not when they put it online, and some post weeks later. What we control is
how soon we look again. A source that is offline counts against us here, because
the reader misses its notices either way: one state out for the whole 28 days
costs 2.1 points.

**Where the numbers come from.** The first two need `PROMETHEUS_URL` and
`TRAEFIK_SERVICE` (set in the HelmRelease, w_homelab). Without them, or when
Prometheus doesn't answer, the page says "Not available".
