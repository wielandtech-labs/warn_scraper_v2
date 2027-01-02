// Load test for a review app. How to run it: docs/load-test.md.
//
// Sends prod's mix of requests (counted from its access log, 2027-01-02) at a
// fixed rate, one rate after the other, and prints a table per rate. The rate
// is kept up however slowly the app answers, as real visitors do.
import { check } from "k6";
import exec from "k6/execution";
import http from "k6/http";

const BASE = __ENV.BASE || "";
// Never prod: a review app, or a copy on this machine.
if (!/^(https:\/\/pr-\d+-warn-v2\.review\.wielandtech\.com|http:\/\/127\.0\.0\.1:\d+)$/.test(BASE)) {
  throw new Error(`BASE must be a warn-v2 review app or http://127.0.0.1:<port>, got "${BASE}"`);
}

const RATES = (__ENV.RATES || "10,20,40,60,80,120").split(",").map(Number);
const SECONDS = Number(__ENV.SECONDS || 40);
const PAUSE = 10; // lets a backlog drain before the next rate

const KINDS = ["company page", "notice page", "notice list", "deep list", "home", "notice api"];
// Out of 100 requests.
const MIX = [[50, "company page"], [72, "notice page"], [88, "notice list"], [94, "deep list"],
  [96, "home"], [100, "notice api"]];

const scenarios = {};
const thresholds = {};
RATES.forEach((rate, i) => {
  const step = `r${rate}`;
  scenarios[step] = {
    executor: "constant-arrival-rate", rate, timeUnit: "1s", duration: `${SECONDS}s`,
    startTime: `${i * (SECONDS + PAUSE)}s`, gracefulStop: `${PAUSE}s`,
    preAllocatedVUs: rate * 2, maxVUs: rate * 15, tags: { step },
  };
  // k6 only reports a metric per tag when a threshold names it; these always pass.
  thresholds[`http_req_duration{step:${step}}`] = ["max>=0"];
  thresholds[`http_req_failed{step:${step}}`] = ["rate>=0"];
  thresholds[`http_reqs{step:${step}}`] = ["count>=0"];
  thresholds[`dropped_iterations{scenario:${step}}`] = ["count>=0"];
  for (const kind of KINDS) thresholds[`http_req_duration{step:${step},kind:${kind}}`] = ["max>=0"];
});

export const options = {
  scenarios, thresholds,
  // The address to connect to instead of the public one, e.g. the ingress on the LAN.
  hosts: __ENV.VIA ? { [BASE.replace(/^https?:\/\//, "")]: __ENV.VIA } : {},
  discardResponseBodies: true,
  summaryTrendStats: ["med", "p(95)", "p(99)", "max"],
  setupTimeout: "60s",
};

export function setup() {
  const notices = [];
  const companies = [];
  let total = 0;
  for (let i = 0; i < 10; i++) {
    const r = http.get(`${BASE}/api/notices?limit=500&offset=${i * 9000}`, { responseType: "text" });
    if (r.status !== 200) throw new Error(`setup: /api/notices answered ${r.status}`);
    const page = r.json();
    total = page.total;
    for (const n of page.items) {
      notices.push(n.notice_id);
      if (n.company) companies.push(n.company.id);
    }
  }
  if (!notices.length || !companies.length) throw new Error("setup: no notices; was seed-demo run?");
  for (const path of ["/", `/notices/${notices[0]}`, `/companies/${companies[0]}`]) {
    const { status } = http.get(BASE + path);
    if (status !== 200) throw new Error(`setup: ${path} answered ${status}; is the website built in?`);
  }
  return { notices, companies, total };
}

const pick = (list) => list[Math.floor(Math.random() * list.length)];

export default function (data) {
  const roll = Math.random() * 100;
  const kind = MIX.find(([upTo]) => roll < upTo)[1];
  const path = {
    "company page": () => `/companies/${pick(data.companies)}`,
    "notice page": () => `/notices/${pick(data.notices)}`,
    "notice list": () => "/api/notices",
    "deep list": () => `/api/notices?limit=500&offset=${500 * Math.floor((Math.random() * data.total) / 500)}`,
    "home": () => "/",
    "notice api": () => `/api/notices/${pick(data.notices)}${pick(["", "/event", "/news"])}`,
  }[kind]();
  const r = http.get(BASE + path, { tags: { kind, step: exec.scenario.name }, timeout: "20s" });
  check(r, { "status 200": (x) => x.status === 200 });
}

export function handleSummary({ metrics }) {
  const ms = (m, stat) => (m && m.values[stat] !== undefined ? Math.round(m.values[stat]) : "-");
  const out = ["| Sent/s | Answered/s | Not sent | Failed | Median ms | p95 ms | p99 ms |",
    "|---|---|---|---|---|---|---|"];
  const kinds = [`| p95 ms at | ${KINDS.join(" | ")} |`, `|---|${KINDS.map(() => "---").join("|")}|`];
  for (const rate of RATES) {
    const tag = `step:r${rate}`;
    const time = metrics[`http_req_duration{${tag}}`];
    const count = metrics[`http_reqs{${tag}}`];
    const failed = metrics[`http_req_failed{${tag}}`];
    const dropped = metrics[`dropped_iterations{scenario:r${rate}}`];
    out.push(`| ${rate} | ${count ? (count.values.count / SECONDS).toFixed(1) : 0} `
      + `| ${dropped ? dropped.values.count : 0} `
      + `| ${failed ? (failed.values.rate * 100).toFixed(1) : "-"}% `
      + `| ${ms(time, "med")} | ${ms(time, "p(95)")} | ${ms(time, "p(99)")} |`);
    kinds.push(`| ${rate}/s | ${KINDS.map((k) => ms(metrics[`http_req_duration{${tag},kind:${k}}`], "p(95)")).join(" | ")} |`);
  }
  return { stdout: `\n${out.join("\n")}\n\n${kinds.join("\n")}\n` };
}
