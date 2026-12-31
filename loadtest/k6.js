// Redirect load test: a realistic read-heavy mix against the compose stack.
//
//   CREATE_LIMIT=1000 docker compose up --build    (setup makes 200 links from one address)
//   k6 run loadtest/k6.js
//
// Setup creates 200 links. Traffic follows a skewed distribution (a few links
// get most clicks, like real life), plus 2% requests for codes that don't exist
// to exercise negative caching. Redirects are not followed: we measure our
// service, not the destination sites.
import http from "k6/http";
import { check } from "k6";

const BASE = __ENV.BASE_URL || "http://localhost:8080";
const LINKS = 200;

export const options = {
  scenarios: {
    redirects: {
      executor: "ramping-arrival-rate",
      startRate: 200,
      timeUnit: "1s",
      preAllocatedVUs: 200,
      maxVUs: 2000,
      stages: [
        { target: 1000, duration: "30s" },
        { target: 3000, duration: "1m" },
        { target: 3000, duration: "1m" },
        { target: 0, duration: "15s" },
      ],
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.01"],
    "http_req_duration{kind:redirect}": ["p(95)<25", "p(99)<50"],
  },
};

export function setup() {
  const codes = [];
  for (let i = 0; i < LINKS; i++) {
    const res = http.post(`${BASE}/api/links`, JSON.stringify({ url: `https://example.com/page/${i}` }), {
      headers: { "Content-Type": "application/json" },
    });
    if (res.status === 201) codes.push(res.json("code"));
  }
  if (codes.length < LINKS) throw new Error(`only ${codes.length} of ${LINKS} links were made: start the stack with CREATE_LIMIT=1000`);
  return { codes };
}

http.setResponseCallback(http.expectedStatuses(201, 302, 404));

export default function ({ codes }) {
  if (Math.random() < 0.02) {
    const res = http.get(`${BASE}/zz${Math.floor(Math.random() * 1e6)}`, { redirects: 0, tags: { kind: "missing" } });
    check(res, { "unknown code is 404": (r) => r.status === 404 });
    return;
  }
  // Skewed: squaring a uniform number favours low indices (popular links).
  const code = codes[Math.floor(Math.random() ** 2 * codes.length)];
  const res = http.get(`${BASE}/${code}`, { redirects: 0, tags: { kind: "redirect" } });
  check(res, {
    "is a 302": (r) => r.status === 302,
    "served from cache": (r) => r.headers["X-Cache"] === "HIT",
  });
}
