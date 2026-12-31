# Snip: a URL shortener built for the hot path

![CI](https://github.com/Aya04LA/url-shortener/actions/workflows/ci.yml/badge.svg)

A URL shortener where a cached redirect costs **one Redis round trip and no database query**, and the click is still counted. Analytics flow through a Redis Stream to a batching worker, off the request path. The page includes a live "under the hood" panel, so you can watch the cache hit rate and the click queue as you use it.

![Making a short link, clicking it, and watching its numbers](docs/demo.gif)

<sub>The clicks in this recording come from a script.</sub>

## What it shows

| | |
|---|---|
| **Low-latency reads** | Cache hit = a single Lua script that reads the link and records the click atomically. Each reply says how it was answered and how long that took (`X-Cache` and `Server-Timing` headers). |
| **Async processing** | Clicks go onto a Redis Stream and an aggregator consumes them in batches via a consumer group, folding up to 500 clicks into a handful of upserts. |
| **Reliability** | Events are acknowledged only after the database commit. A failed batch is retried by the same worker; a crashed worker's events are claimed by another. CI kills the worker in the middle of the traffic and checks that every click is counted. |
| **ID generation** | Database id → keyed Feistel permutation → base62. Two ids never give the same code, and you can't find other links by counting. |
| **Caching strategy** | Cache-aside with TTLs, negative caching for unknown codes, new links cached right away, and no way for a slow instance to bring a deleted link back. |
| **Graceful degradation** | Redis down: links still redirect, and can be made and deleted; only those clicks aren't counted. Postgres down: cached links still redirect, and their clicks are counted later. CI stops both and checks. |
| **Service reuse** | Link creation can be limited by [Rate Limiter Lab](https://github.com/Aya04LA/ratelimiter-lab)'s `/v1/check` (project #1). Without it, or when it's down, a simpler built-in limit takes over. |
| **Safety & privacy** | Blocks `javascript:`/`data:` links, `user@host` phishing URLs, private addresses and redirect loops, and shows look-alike names (`аpple.com` with a Cyrillic а) as `xn--…`. Stores no IP addresses or user agents, only a referrer host and a device class. Delete tokens are stored hashed. |
| **Interface craft** | Swipe-to-delete with 1:1 tracking, momentum projection, rubber-banding and undo instead of a confirm dialog, and the same with a keyboard or a screen reader; spring-driven motion throughout; reduced-motion, reduced-transparency and high-contrast support. |
| **Testing** | 190 tests across both store backends; CI runs them against real Redis **and** real Postgres, then starts all seven containers and stops the worker, Redis and Postgres in turn. |

## Architecture

```mermaid
flowchart LR
    B[Browser] -->|GET /abc1234| API[Snip API<br/>stateless × N]
    API -->|"1 round trip:<br/>GET link + XADD click"| R[(Redis<br/>cache + stream)]
    API -.->|cache miss only| PG[(PostgreSQL)]
    R -->|consumer group| W[Aggregator<br/>batches ≤ 500]
    W -->|upsert aggregates| PG
    API -->|POST /api/links| RL[Rate Limiter Lab<br/>/v1/check]
```

**A redirect, step by step**

1. `RESOLVE` Lua script: `GET link:<code>` → if found, `XADD clicks …` and bump metrics, all in one round trip → `302`.
2. Cache miss: query Postgres → pipeline `SET link:<code>` (1 h, only if nothing is there) + `XADD` → `302`. A hundred visitors at once cost one query per instance, not a hundred.
3. Unknown code: cache an empty value for 60 s, so the next lookup stops at Redis → `404`.

**A click, after the redirect**

The aggregator `XREADGROUP`s up to 500 events, pre-aggregates them in Python by (link, minute) and (link, referrer/device), writes them with multi-row `INSERT … ON CONFLICT DO UPDATE`, commits, then `XACK`s. Fifty clicks on one link in one minute become **one** row update; there's a test for exactly that.

```
app/
├── main.py      HTTP layer: redirect hot path, create/delete/stats, system metrics
├── store.py     Redis (Lua) and in-memory implementations of cache + queue + metrics
├── worker.py    the aggregator: retry own pending → claim stale → read new
├── db.py        SQLAlchemy models, link creation, batched click upserts, stats queries
├── codes.py     Feistel permutation + base62
├── urls.py      URL/alias validation, device and referrer classification
├── ratelimit.py who may create how many links: Rate Limiter Lab, or a built-in counter
└── static/      vanilla JS + CSS, no build step
```

## Design decisions & trade-offs

**302, not 301.** A 301 is cached by browsers, so repeat clicks never reach the server and go uncounted. `302` + `Cache-Control: no-store` keeps analytics accurate at the cost of one request per click, which is the request we've optimized.

**One Lua script on the hot path.** Reading the link and recording the click as separate commands would be two round trips, or a pipeline that can't depend on the GET's result. The script does both atomically. *Caveat:* it touches three keys (link, stream, metrics), so on Redis Cluster they'd need to share a hash slot. The fix is to shard the stream per slot (`clicks:{code}`-style tags) with one consumer group per shard.

**Feistel-permuted ids instead of random codes.** Random codes collide more and more as the table fills, so every insert has to be ready to try again. Sequential ids have no collisions but are enumerable. A keyed 4-round Feistel network over 42 bits, with cycle-walking into a 2⁴¹ domain, gives a bijection: unique like a counter, opaque like random. 2⁴¹ < 62⁷, so codes are always 7 characters. Custom aliases share the namespace, so there is one check left: if someone already chose a generated code as an alias, the code is re-rolled into a reserved half of the domain that no real id maps to. Four rounds are enough to hide the order, not a proof of secrecy: a short link is not a password.

**At-least-once analytics.** The worker commits to Postgres, then acknowledges the stream entries. A crash between the two re-delivers the batch, so a few clicks could be counted twice. The alternative (ack first) risks losing them. For click counts, rare over-counting beats silent loss. Exactly-once would store each batch's stream IDs in a `processed_batches` table inside the same transaction and skip duplicates.

**What can get lost.** Clicks made while Redis is down or overloaded (each instance reports its own number in `/api/system`), and the oldest ones if the worker is away for more than 100,000 clicks. If Redis restarts without its data, the waiting clicks are gone, and counting goes on with a new consumer group.

**Bounded stream.** `XADD … MAXLEN ~ 100000`: if the worker is down long enough, the oldest unprocessed clicks are dropped instead of Redis running out of memory. Redis runs with `volatile-lru`, so under memory pressure it evicts *cache entries* (which have TTLs) and never the stream.

**Cache invalidation.** Three cases, each with a test:

- Someone visits `/launch` before the alias exists, so "doesn't exist" is cached. Creating the alias overwrites that.
- Instance A reads a link from Postgres, instance B deletes it, and only then A writes the cache. If B just removed the entry, A would bring the link back. So deleting leaves a "doesn't exist" entry behind, and filling after a miss never overwrites (`SET NX`).
- Redis is down during the delete and still holds the link when it returns. The instance keeps trying to remove it, and a cached entry lives for an hour at most.

**No accounts.** Creating a link returns a one-time *manage token* (stored as a SHA-256 hash) that authorizes deletion. The UI keeps it in `localStorage`. That's appropriate for a demo; a product would attach links to users. It also means the numbers of a link are open to anyone who has the link, and the page says so.

**Aliases are case-sensitive**, like the generated codes. `/Launch` and `/launch` can be two links.

**Schema via `create_all`.** Fine for a small, additive schema. Instances that start together take turns with a Postgres advisory lock, because "create if it doesn't exist" isn't atomic there. A real deployment would use Alembic migrations.

## Performance

`k6 run loadtest/k6.js` against `docker compose up` (3 API instances + worker + Redis + Postgres): 200 links, skewed popularity, 2% unknown codes, ramping to 3,000 req/s.

Six runs on GitHub Actions machines (31 December 2026). Each has 4 vCPUs, shared by k6, nginx, 3 API instances, the worker, Redis and Postgres:

| | Fastest run | Slowest run |
|---|---|---|
| Processor | AMD EPYC 9V45 | AMD EPYC 9V74 |
| Redirect, median | 1.0 ms | 13 ms |
| p95 | 8.6 ms | 386 ms |
| p99 | 25 ms | 1.8 s |
| Failed requests | 0 of 340,668 | 0 of 326,787 |
| Redirects counted | all 333,625 | 319,646 of 320,113 (99.85%) |

98% of lookups were answered by the cache; the other 2% asked for codes that don't exist. Over all six runs, 1,975,266 of 1,976,233 redirects were counted, and the queue was empty when the traffic stopped.

3,000 requests/s is more than the slower machines can take with everything on 4 vCPUs: two runs met the latency goals (p95 under 25 ms, p99 under 50 ms), four didn't. When a request waits over a second for a Redis connection, the app redirects from Postgres and gives up the click. That's where the 967 went.

The first round of this test showed the worker falling behind by up to 55,000 clicks. It sent one `UPDATE` per link; now one statement adds up the whole batch, about three times as fast.

To repeat it, start the *Load test* workflow, or run `CREATE_LIMIT=1000 docker compose up --build --detach --wait` and then `k6 run loadtest/k6.js`.

## Scaling it further

1. **Read path:** add a small in-process LRU in front of Redis for the hottest links (with a short TTL), so viral links don't even cost a Redis round trip.
2. **Redis Cluster:** hash-tag the stream per shard as described above; run one aggregator group per shard.
3. **Write path:** the aggregator already batches; at higher volume, partition the stream and run more workers, and move aggregates to a time-series store (ClickHouse/Timescale) with rollups.
4. **Database:** link lookups are by unique code, so read replicas handle cache misses easily; partition `click_minutes` by time and expire old minute rows into hourly rollups.
5. **Edge:** cache redirects at a CDN for links that don't need per-click analytics.

## Running it

**Locally, no services needed** (SQLite + in-memory store, worker runs in-process):

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
# → http://localhost:8000
```

**Full distributed setup** (3 API instances + worker + Redis + Postgres + nginx):

```bash
docker compose up --build
# → http://localhost:8080
```

To have [Rate Limiter Lab](https://github.com/Aya04LA/ratelimiter-lab) limit the creation of links, run it and set `RATE_LIMITER_URL`.

**Tests:**

```bash
pytest                                   # fakeredis + SQLite
REDIS_TEST_URL=redis://localhost:6379 DATABASE_TEST_URL=postgresql://user:pass@localhost/test pytest
```

**Break it on purpose**, with the stack above running:

```bash
python3 deploy/smoke.py http://localhost:8080 --break
```

## Putting it online

On **Vercel**, with free databases from its marketplace:

1. Import this repository. `vercel.json` and `api/index.py` do the rest.
2. In the project's **Storage** tab, add **Neon** (Postgres) and **Upstash for Redis**. They set `DATABASE_URL` and `REDIS_URL` or `KV_URL`.
3. Redeploy once, so that the app sees them. `/health` should answer `"database": true, "cache": true`.

Vercel only runs code while it answers a request, so there's no background worker there. Waiting clicks are added up when someone opens a page that shows the numbers (`DRAIN_ON_READ`).

Any host that runs a **container** works too: keep `RUN_WORKER=true` and a single instance needs nothing else.

An open shortener attracts spam and phishing. So the Vercel setup allows 10 links per minute per visitor and 300 a day in total, and links stop working after 30 days. That slows abuse down, it doesn't prevent it. If you set `ADMIN_TOKEN`, you can remove any link:

```bash
curl -X DELETE -H "Authorization: Bearer $ADMIN_TOKEN" https://your-site/api/links/<code>
```

## Configuration

| Variable | Default | |
|---|---|---|
| `DATABASE_URL` / `POSTGRES_URL` | SQLite file | Postgres URLs from Neon/Render/Supabase work as-is (`sslmode` is translated) |
| `REDIS_URL` / `KV_URL` | in-memory | Redis cache + stream |
| `SECRET_KEY` | from the Postgres URL, or a public dev key | Keys the Feistel permutation. Existing links keep working if it changes |
| `PUBLIC_BASE_URL` | request host | Used to build short links |
| `CREATE_LIMIT`, `CREATE_WINDOW` | 20 per 60 s | Links per visitor; 0 = no limit |
| `CREATE_PER_DAY` | 0 (no limit) | Links by all visitors together |
| `RATE_LIMITER_URL` | unset | Rate Limiter Lab base URL; decides `CREATE_LIMIT` instead of the built-in counter |
| `LINK_DAYS` | 0 (never) | Links stop working after this many days |
| `ADMIN_TOKEN` | unset | Can delete any link |
| `CLIENT_IP_HEADER` | unset | Header with the visitor's address, if your host sets one itself |
| `FORWARDED_ALLOW_IPS` | 127.0.0.1 | Proxies whose `X-Forwarded-For` is believed (uvicorn) |
| `RUN_WORKER` | `true` | Run the aggregator inside the web process |
| `DRAIN_ON_READ` | `false` | Count waiting clicks when someone looks at the numbers |
| `CACHE_TTL` | 3600 | Seconds a link stays cached |

## API

| Endpoint | |
|---|---|
| `POST /api/links` | `{url, alias?}` → `201 {code, short_url, stats_url, manage_token}` · `409` alias taken · `422` invalid · `429` rate limited |
| `GET /{code}` | `302` to the destination (`X-Cache`, `Server-Timing`) · `404` |
| `GET /api/links/{code}/stats` | totals, last 60 minutes, last 24 hours, referrers, devices |
| `DELETE /api/links/{code}` | `Authorization: Bearer <manage_token>` → `204` |
| `GET /api/system` | cache hit rate, queue backlog, uncounted clicks, worker heartbeat |
| `GET /health` | `503` when the database is down · `GET /health/live`: is the process running |
| `GET /docs` | interactive OpenAPI docs |

## Licence

[MIT](LICENSE)
