import httpx

from app.ratelimit import RateLimitClient

MOBILE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"
DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0"


async def shorten(client, url="https://example.com/a/long/path", **extra) -> dict:
    r = await client.post("/api/links", json={"url": url, **extra})
    assert r.status_code == 201, r.text
    return r.json()


async def test_create_returns_short_link_and_manage_token(client):
    link = await shorten(client)
    assert len(link["code"]) == 7
    assert link["short_url"] == f"http://test/{link['code']}"
    assert link["stats_url"] == f"http://test/s/{link['code']}"
    assert len(link["manage_token"]) >= 32


async def test_redirect_misses_then_hits_cache(client):
    link = await shorten(client)
    first = await client.get(f"/{link['code']}")
    second = await client.get(f"/{link['code']}")
    assert first.status_code == second.status_code == 302
    assert first.headers["location"] == "https://example.com/a/long/path"
    assert (first.headers["x-cache"], second.headers["x-cache"]) == ("MISS", "HIT")
    assert first.headers["cache-control"] == "private, no-store"
    assert "resolve;" in second.headers["server-timing"]
    head = await client.head(f"/{link['code']}", headers={"user-agent": "curl/8.5.0"})
    assert head.status_code == 302 and head.headers["x-cache"] == "HIT"


async def test_unknown_codes_are_negatively_cached(client):
    assert (await client.get("/nope123")).status_code == 404
    assert (await client.get("/nope123")).status_code == 404
    system = (await client.get("/api/system")).json()
    assert system["lookups"] == 2
    assert system["cache_hit_rate"] == 0.5  # the second lookup never reached the database


async def test_new_alias_clears_stale_negative_cache(client):
    assert (await client.get("/launch-day")).status_code == 404  # now cached as "missing"
    await shorten(client, alias="launch-day")
    r = await client.get("/launch-day")
    assert r.status_code == 302


async def test_alias_conflicts_and_validation(client):
    await shorten(client, alias="taken")
    r = await client.post("/api/links", json={"url": "https://example.com", "alias": "taken"})
    assert r.status_code == 409 and r.json()["field"] == "alias"
    r = await client.post("/api/links", json={"url": "https://example.com", "alias": "api"})
    assert r.status_code == 422 and r.json()["field"] == "alias"


async def test_invalid_urls_are_rejected_with_a_field(client):
    for url in ["javascript:alert(1)", "http://test/abc1234", ""]:
        r = await client.post("/api/links", json={"url": url})
        assert r.status_code == 422, url
        assert r.json()["field"] == "url"


async def test_clicks_flow_through_the_queue_into_stats(client, aggregator):
    link = await shorten(client)
    code = link["code"]
    await client.get(f"/{code}", headers={"user-agent": MOBILE, "referer": "https://news.ycombinator.com/x"})
    await client.get(f"/{code}", headers={"user-agent": DESKTOP})
    await client.get(f"/{code}", headers={"user-agent": DESKTOP})

    # Nothing is written to the database on the redirect path...
    assert (await client.get(f"/api/links/{code}/stats")).json()["total"] == 0
    assert (await client.get("/api/system")).json()["queue_backlog"] == 3

    # ...until the aggregator drains the queue.
    assert await aggregator.run_once(block=0.1) == 3
    stats = (await client.get(f"/api/links/{code}/stats")).json()
    assert stats["total"] == 3
    assert stats["last_60m"][-1] == 3 and sum(stats["last_60m"]) == 3
    assert stats["last_24h"][-1] == 3
    assert {d["value"]: d["count"] for d in stats["devices"]} == {"desktop": 2, "mobile": 1}
    assert {d["value"]: d["count"] for d in stats["referrers"]} == {"direct": 2, "news.ycombinator.com": 1}
    assert (await client.get("/api/system")).json()["queue_backlog"] == 0


async def test_minute_buckets_follow_time(client, aggregator, clock):
    code = (await shorten(client))["code"]
    await client.get(f"/{code}")
    clock.advance(120)
    await client.get(f"/{code}")
    await aggregator.run_once(block=0.1)
    stats = (await client.get(f"/api/links/{code}/stats")).json()
    assert stats["last_60m"][-1] == 1 and stats["last_60m"][-3] == 1


async def test_delete_requires_the_right_token(client, aggregator):
    link = await shorten(client)
    code, token = link["code"], link["manage_token"]
    await client.get(f"/{code}")  # cached + one click queued

    assert (await client.delete(f"/api/links/{code}")).status_code == 401
    bad = await client.delete(f"/api/links/{code}", headers={"authorization": "Bearer wrong"})
    assert bad.status_code == 403
    ok = await client.delete(f"/api/links/{code}", headers={"authorization": f"Bearer {token}"})
    assert ok.status_code == 204

    assert (await client.get(f"/{code}")).status_code == 404  # cache invalidated
    assert (await client.get(f"/api/links/{code}/stats")).status_code == 404
    assert await aggregator.run_once(block=0.1) == 1  # the queued click is dropped safely


async def test_rate_limited_by_the_limiter_service(make_client):
    def deny(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/check"
        return httpx.Response(200, json={"allowed": False, "retry_after": 4.2})

    client = make_client(limiter=RateLimitClient("http://limiter", 20, 60, transport=httpx.MockTransport(deny)))
    r = await client.post("/api/links", json={"url": "https://example.com"})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "4"


async def test_fails_open_when_limiter_is_down(make_client):
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    client = make_client(limiter=RateLimitClient("http://limiter", 20, 60, transport=httpx.MockTransport(down)))
    await shorten(client)


async def test_redirects_keep_working_when_cache_is_down(make_client, store):
    link = await shorten(make_client())

    class BrokenCache:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def resolve(self, *args):
            raise ConnectionError("redis down")

    r = await make_client(store_override=BrokenCache(store)).get(f"/{link['code']}")
    assert r.status_code == 302
    assert r.headers["x-cache"] == "BYPASS"


async def test_pages_and_health(client):
    assert "text/html" in (await client.get("/")).headers["content-type"]
    assert "text/html" in (await client.get("/s/abc1234")).headers["content-type"]
    assert (await client.get("/health")).json()["status"] == "ok"
    assert (await client.get("/static/app.css")).status_code == 200
