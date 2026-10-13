# Snip: a URL shortener built for the hot path

![CI](https://github.com/Aya04LA/url-shortener/actions/workflows/ci.yml/badge.svg)

**Live demo → _coming soon_**

A URL shortener where a redirect costs **one Redis round trip and no database query**, while every click is still counted. Analytics flow through a Redis Stream to a batching worker, off the request path. The page includes a live "under the hood" panel, so you can watch the cache hit rate and the click queue as you use it.

<!-- Add a screenshot or GIF here: docs/demo.gif -->

## What it shows

| | |
|---|---|
| **Low-latency reads** | Cache hit = a single Lua script that reads the link and records the click atomically. On a local run, a hit resolves in **0.24 ms** vs **13.5 ms** for a database miss (`Server-Timing` header). |
| **Async processing** | Clicks go onto a Redis Stream and an aggregator consumes them in batches via a consumer group, folding 500 clicks into a handful of upserts. |
| **Reliability** | Events are acknowledged only after the database commit. A failed batch is retried by the same worker; a crashed worker's events are claimed by another. Tested. |
| **ID generation** | Database id → keyed Feistel permutation → base62. Unique by construction (no collision checks), but not guessable. |
| **Caching strategy** | Cache-aside with TTLs, negative caching for unknown codes, explicit invalidation on delete and on alias creation. |
| **Graceful degradation** | Redis down: redirects keep working from Postgres (`X-Cache: BYPASS`). Rate limiter down: creation fails open. |
| **Service reuse** | Link creation is rate limited by calling [Rate Limiter Lab](https://github.com/Aya04LA/ratelimiter-lab)'s `/v1/check` (project #1). |
| **Safety & privacy** | Blocks `javascript:`/`data:` links, `user@host` phishing URLs and redirect loops. Stores no IPs or user agents, only a referrer host and a device class. Delete tokens are stored hashed. |
| **Interface craft** | Swipe-to-delete with 1:1 tracking, momentum projection, rubber-banding and undo instead of a confirm dialog; spring-driven motion throughout; reduced-motion, reduced-transparency and high-contrast support. |
| **Testing** | 70 tests across both store backends; CI runs them against real Redis **and** real Postgres. |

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
2. Cache miss: query Postgres → pipeline `SET link:<code>` (24 h TTL) + `XADD` → `302`.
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
├── ratelimit.py client for the Rate Limiter Lab service (fail-open)
└── static/      vanilla JS + CSS, no build step
```

## Design decisions & trade-offs

**302, not 301.** A 301 is cached by browsers, so repeat clicks never reach the server and go uncounted. `302` + `Cache-Control: no-store` keeps analytics accurate at the cost of one request per click, which is the request we've optimized.

**One Lua script on the hot path.** Reading the link and recording the click as separate commands would be two round trips, or a pipeline that can't depend on the GET's result. The script does both atomically. *Caveat:* it touches three keys (link, stream, metrics), so on Redis Cluster they'd need to share a hash slot. The fix is to shard the stream per slot (`clicks:{code}`-style tags) with one consumer group per shard.

**Feistel-permuted ids instead of random codes.** Random codes need a uniqueness check (and retries) on every insert, and get collision-prone as the table fills. Sequential ids have no collisions but are enumerable. A keyed 4-round Feistel network over 42 bits, with cycle-walking into a 2⁴¹ domain, gives a bijection: unique like a counter, opaque like random. 2⁴¹ < 62⁷, so codes are always 7 characters. Custom aliases share the namespace; the rare generated code that collides with one is re-rolled into a reserved half of the domain that no real id maps to.

**At-least-once analytics.** The worker commits to Postgres, then acknowledges the stream entries. A crash between the two re-delivers the batch, so a few clicks could be counted twice. The alternative (ack first) risks losing them. For click counts, rare over-counting beats silent loss. Exactly-once would store each batch's stream IDs in a `processed_batches` table inside the same transaction and skip duplicates.

**Bounded stream.** `XADD … MAXLEN ~ 100000`: if the worker is down long enough, the oldest unprocessed clicks are dropped instead of Redis running out of memory. Redis runs with `volatile-lru`, so under memory pressure it evicts *cache entries* (which have TTLs) and never the stream.

**Cache invalidation.** Deletes evict the cache entry. A subtler case: if someone visits `/launch` before the alias exists, a negative entry is cached; creating the alias later explicitly clears it. Without that, the new link would 404 for up to a minute. There's a test for it.

**No accounts.** Creating a link returns a one-time *manage token* (stored as a SHA-256 hash) that authorizes deletion. The UI keeps it in `localStorage`. That's appropriate for a demo; a product would attach links to users.

**Schema via `create_all`.** Fine for a small, additive schema. A real deployment would use Alembic migrations.

## Performance

`k6 run loadtest/k6.js` against `docker compose up` (3 API instances + worker + Redis + Postgres): 200 links, skewed popularity, 2% unknown codes, ramping to 3,000 req/s.

| Metric | Result |
|---|---|
| Peak throughput | _fill in_ req/s |
| Redirect p50 / p95 / p99 | _fill in_ |
| Cache hit rate | _fill in_ (from the Under the hood panel) |
| Error rate (5xx) | _fill in_ |
| Hardware | _fill in_ |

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

To rate limit creation, run [Rate Limiter Lab](https://github.com/Aya04LA/ratelimiter-lab) and set `RATE_LIMITER_URL`.

**Tests:**

```bash
pytest                                   # fakeredis + SQLite
REDIS_TEST_URL=redis://localhost:6379 DATABASE_TEST_URL=postgresql://user:pass@localhost/test pytest
```

**Deploying for free:** the app is one container plus Postgres and Redis. Free tiers that fit: Neon (Postgres) and Upstash (Redis), plus any container host. Keep `RUN_WORKER=true` when running a single instance, so the aggregator runs in-process. Set a real `SECRET_KEY`: it keys the code permutation, so keep it stable or existing codes will no longer match new ones.

## Configuration

| Variable | Default | |
|---|---|---|
| `DATABASE_URL` | SQLite file | Postgres URLs from Neon/Render/Supabase work as-is (`sslmode` is translated) |
| `REDIS_URL` / `KV_URL` | in-memory | Redis cache + stream |
| `SECRET_KEY` | dev key | Keys the Feistel permutation |
| `PUBLIC_BASE_URL` | request host | Used to build short links |
| `RATE_LIMITER_URL` | unset | Rate Limiter Lab base URL; `CREATE_LIMIT` / `CREATE_WINDOW` set the rule (20 per 60 s) |
| `RUN_WORKER` | `true` | Run the aggregator inside the web process |

## API

| Endpoint | |
|---|---|
| `POST /api/links` | `{url, alias?}` → `201 {code, short_url, stats_url, manage_token}` · `409` alias taken · `422` invalid · `429` rate limited |
| `GET /{code}` | `302` to the destination (`X-Cache`, `Server-Timing`) · `404` |
| `GET /api/links/{code}/stats` | totals, last 60 minutes, last 24 hours, referrers, devices |
| `DELETE /api/links/{code}` | `Authorization: Bearer <manage_token>` → `204` |
| `GET /api/system` | cache hit rate, queue backlog, worker heartbeat |
| `GET /docs` | interactive OpenAPI docs |
