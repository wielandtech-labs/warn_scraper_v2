# Load test

Finds how many requests per second the site can answer, and what gives out first. It runs
against a review app, never prod: `benchmarks/load/load.js` refuses any other address.

## Run it

1. Put the label `review-app` on a pull request in this repo. `.github/workflows/review-app.yml`
   builds its image and w_homelab deploys it to
   `https://pr-<number>-warn-v2.review.wielandtech.com`, with 98,000 made-up notices
   (`warn-v2 seed-demo`), the CPU and memory prod's API and Postgres have, and no rate limit.
2. From a machine on the LAN that isn't running the review app's pods:

   ```bash
   docker run --rm -v "$PWD/benchmarks/load:/load:ro" \
     -e BASE=https://pr-<number>-warn-v2.review.wielandtech.com -e VIA=<ingress LAN address> \
     grafana/k6 run --quiet /load/load.js
   ```

   It takes 5 minutes: 40 seconds at each of 10, 20, 40, 60, 80 and 120 requests per second
   (`RATES`, `SECONDS` change that). `VIA` connects straight to the ingress; without it
   the load goes through the public front-end server, which prod uses too.
3. Meanwhile watch CPU, throttling and memory of both pods (namespace `warn-v2-pr-<number>`) in
   Prometheus, to see which one reaches its limit.
4. Take the label off; that removes the review app.

## What it sends

The mix of prod's access log on 2027-01-02, without the calls that cost money: 50% company pages,
22% notice pages, 16% the first page of `/api/notices`, 6% a page of 500 notices somewhere deep
in the list (programs copying all of it), 4% one notice from the API, 2% the home page.

The made-up data has prod's number of rows and its spread over states, companies and sizes. It
has no BLS figures, letters, PDFs or reports, so it says nothing about the pages built on those.
