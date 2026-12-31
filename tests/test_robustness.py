"""What happens when something is missing, slow, hostile or simultaneous."""

import asyncio
import os

import httpx
import pytest
import redis.asyncio as redis
from sqlalchemy import func, select

from app.config import DEV_SECRET, Settings
from app.db import ClickDim, Database, DatabaseUnavailable, Link
from app.ratelimit import CreateLimiter, RateLimitClient
from app.store import RedisStore, Resolved

from .test_api import shorten


class Down:
    """A store whose Redis can't be reached. `only` limits that to some calls."""

    def __init__(self, inner, only=None) -> None:
        self.inner, self.only, self.back = inner, only, False

    def __getattr__(self, name):
        real = getattr(self.inner, name)
        if not callable(real) or self.back or name == "close" or (self.only and name not in self.only):
            return real

        async def fail(*args, **kwargs):
            raise redis.ConnectionError("redis down")

        fail.__name__ = name
        return fail


def bearer(link: dict) -> dict:
    return {"authorization": f"Bearer {link['manage_token']}"}


# ---------- Redis down ----------


async def test_everything_but_counting_works_without_redis(make_client, store):
    client = make_client(store_override=Down(store))
    link = await shorten(client, alias="no-redis")
    r = await client.get("/no-redis")
    assert r.status_code == 302 and r.headers["x-cache"] == "BYPASS"
    assert (await client.get("/unknown")).status_code == 404
    assert (await client.get("/api/links/no-redis/stats")).status_code == 200
    assert (await client.get("/api/system")).status_code == 503
    assert (await client.delete("/api/links/no-redis", headers=bearer(link))).status_code == 204
    assert (await client.get("/no-redis")).status_code == 404


async def test_uncounted_clicks_are_reported(make_client, store):
    flaky = Down(store, only={"resolve"})
    client = make_client(store_override=flaky)
    link = await shorten(client)
    await client.get(f"/{link['code']}")
    assert (await client.get("/api/system")).json()["uncounted_clicks"] == 1


async def test_a_link_deleted_during_an_outage_leaves_the_cache_afterwards(make_client, store, monkeypatch):
    flaky = Down(store, only={"bury"})
    client = make_client(store_override=flaky)
    link = await shorten(client)
    await client.get(f"/{link['code']}")
    nap = asyncio.sleep
    monkeypatch.setattr("app.main.asyncio.sleep", lambda s: nap(0.01))
    assert (await client.delete(f"/api/links/{link['code']}", headers=bearer(link))).status_code == 204
    assert (await client.get(f"/{link['code']}")).status_code == 302  # Redis still has it
    flaky.back = True
    await nap(0.1)
    assert (await client.get(f"/{link['code']}")).status_code == 404


async def test_more_requests_than_connections_are_all_counted():
    url = os.environ.get("REDIS_TEST_URL")
    if not url:
        pytest.skip("needs a real Redis")
    store = RedisStore.from_url(url)
    try:
        await store._r.flushdb()
        await store.put("busy", Resolved(1, "https://example.com"), 60)
        await asyncio.gather(*(store.resolve("busy", 1.0, "direct", "desktop") for _ in range(500)))
        assert (await store.metrics())["backlog"] == 500
    finally:
        await store.close()


# ---------- Database down ----------


async def test_cached_links_survive_a_database_outage(make_client, db, monkeypatch):
    client = make_client()
    link = await shorten(client)
    await client.get(f"/{link['code']}")

    async def down(*args, **kwargs):
        raise DatabaseUnavailable("down")

    monkeypatch.setattr(db, "get_link", down)
    monkeypatch.setattr(db, "create_link", down)
    assert (await client.get(f"/{link['code']}")).status_code == 302
    page = await client.get("/uncached")
    assert page.status_code == 503 and "can't look up this link" in page.text
    api = await client.post("/api/links", json={"url": "https://example.com"})
    assert api.status_code == 503 and "database" in api.json()["error"]


async def test_an_unreachable_database_is_reported_as_such():
    for url in ("postgresql+asyncpg://u:p@127.0.0.1:1/x", "sqlite+aiosqlite:////nonexistent/x.db"):
        database = Database(url)
        with pytest.raises(DatabaseUnavailable):
            await database.get_link("abc")
        assert await database.ping() is False
        await database.close()


async def test_a_hanging_database_does_not_hang_the_visitor():
    async def silent(reader, writer):
        await asyncio.sleep(30)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    database = Database(f"postgresql+asyncpg://u:p@127.0.0.1:{port}/x", {"timeout": 0.2})
    with pytest.raises(DatabaseUnavailable):
        await asyncio.wait_for(database.get_link("abc"), timeout=5)
    await database.close()
    server.close()


async def test_instances_starting_together_create_the_tables_once(db):
    others = [Database(db.engine.url.render_as_string(hide_password=False)) for _ in range(4)]
    from app.db import Base

    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    if db.name == "sqlite":
        others = others[:1]  # SQLite is for one process
    await asyncio.gather(*(d.create_schema() for d in others))
    for d in others:
        await d.close()


# ---------- Several instances, simultaneous requests ----------


async def test_a_popular_uncached_link_costs_one_query(make_client, db, monkeypatch):
    client = make_client()
    link = await shorten(client)
    calls, get = 0, db.get_link

    async def counting(code):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return await get(code)

    monkeypatch.setattr(db, "get_link", counting)
    monkeypatch.setattr("app.store.MemoryStore.resolve", _miss)
    monkeypatch.setattr("app.store.RedisStore.resolve", _miss)
    replies = await asyncio.gather(*(client.get(f"/{link['code']}") for _ in range(50)))
    assert {r.status_code for r in replies} == {302}
    assert calls == 1


async def _miss(*args):
    return None


async def test_a_slow_cache_fill_cannot_bring_a_deleted_link_back(client, store):
    link = await shorten(client)
    await client.delete(f"/api/links/{link['code']}", headers=bearer(link))
    # Another instance read the row just before the delete, and only now fills the cache.
    await store.remember(link["code"], Resolved(1, link["url"]), 3600, 1.0, "direct", "desktop")
    assert (await client.get(f"/{link['code']}")).status_code == 404


async def test_a_slow_miss_cannot_hide_a_new_link(client, store):
    await shorten(client, alias="brand-new")
    await store.remember_missing("brand-new", 60)
    assert (await client.get("/brand-new")).status_code == 302


async def test_one_of_many_gets_the_alias(client):
    replies = await asyncio.gather(
        *(client.post("/api/links", json={"url": "https://example.com", "alias": "race"}) for _ in range(8))
    )
    assert sorted(r.status_code for r in replies) == [201] + [409] * 7


async def test_cache_entries_expire(store, clock):
    await store.put("a", Resolved(1, "https://example.com"), 100)
    await store.remember_missing("b", 60)
    await store.remember("c", Resolved(1, "https://example.com"), 100, 1.0, "", "")
    if isinstance(store, RedisStore):
        assert 90 <= await store._r.ttl("link:a") <= 100
        assert 90 <= await store._r.ttl("link:c") <= 100
        assert 50 <= await store._r.ttl("link:b") <= 60
    clock.advance(61)
    if not isinstance(store, RedisStore):
        assert await store.resolve("b", 1.0, "", "") is None
        clock.advance(40)
        assert await store.resolve("a", 1.0, "", "") is None


async def test_the_queue_is_bounded(store, monkeypatch):
    if not isinstance(store, RedisStore):
        assert store._queue.maxlen
        return
    monkeypatch.setattr("app.store.STREAM_MAXLEN", 100)
    await store.put("a", Resolved(1, "https://example.com"), 100)
    for _ in range(500):
        await store.resolve("a", 1.0, "direct", "bot")
    assert (await store.metrics())["backlog"] < 400  # "~": Redis trims whole blocks


# ---------- Links and codes ----------


async def test_the_token_is_stored_hashed(client, db):
    link = await shorten(client)
    row = await db.get_link(link["code"])
    assert link["manage_token"] not in row.owner_token_hash and len(row.owner_token_hash) == 64


async def test_a_generated_code_someone_took_as_an_alias_is_rolled_again(client, db, settings):
    from app.codes import CodeGenerator

    first = await db.get_link((await shorten(client))["code"])
    taken = CodeGenerator(settings.secret_key.encode()).encode(first.id + 2)
    await shorten(client, alias=taken)
    link = await shorten(client, url="https://example.com/other")
    assert link["code"] != taken and len(link["code"]) == 7
    assert (await client.get(f"/{link['code']}")).headers["location"] == "https://example.com/other"


async def test_a_deleted_links_code_is_not_given_out_again(client):
    old = await shorten(client)
    await client.delete(f"/api/links/{old['code']}", headers=bearer(old))
    assert (await shorten(client))["code"] != old["code"]


async def test_deleting_removes_its_numbers(client, db, aggregator):
    link = await shorten(client)
    await client.get(f"/{link['code']}")
    await aggregator.run_once(block=0.1)
    await client.delete(f"/api/links/{link['code']}", headers=bearer(link))
    async with db.session() as s:
        assert await s.scalar(select(func.count()).select_from(ClickDim)) == 0


async def test_links_expire_when_configured(make_client, db, clock, aggregator):
    client = make_client()
    db.link_days = 30
    link = await shorten(client, alias="short-lived")
    assert (await client.get("/short-lived")).status_code == 302
    clock.advance(30 * 86_400 + 1)
    other = (
        make_client(store_override=type(aggregator.store)(clock))
        if aggregator.store.name == "memory"
        else client
    )
    if aggregator.store.name == "redis":
        await aggregator.store._r.delete("link:short-lived")  # its time to live is over as well
    assert (await other.get("/short-lived")).status_code == 404
    assert (await other.get("/api/links/short-lived/stats")).status_code == 404
    assert (await shorten(other, alias="short-lived"))["manage_token"] != link["manage_token"]
    clock.advance(31 * 86_400)
    await db.prune()
    async with db.session() as s:
        assert await s.scalar(select(func.count()).select_from(Link)) == 0


async def test_the_owner_of_the_site_can_take_a_link_down(make_client):
    client = make_client(admin_token="let-me-in")
    await shorten(client, alias="phishing")
    wrong = await client.delete("/api/links/phishing", headers={"authorization": "Bearer nope"})
    assert wrong.status_code == 403
    right = await client.delete("/api/links/phishing", headers={"authorization": "Bearer let-me-in"})
    assert right.status_code == 204
    # Without an admin token configured, an empty one opens nothing.
    client = make_client()
    await shorten(client, alias="mine")
    r = await client.delete("/api/links/mine", headers={"authorization": "Bearer "})
    assert r.status_code == 403


# ---------- Limits ----------


def remote(handler) -> RateLimitClient:
    return RateLimitClient("http://limiter", 2, 60, transport=httpx.MockTransport(handler))


async def create(client, ip="1.1.1.1") -> httpx.Response:
    return await client.post("/api/links", json={"url": "https://example.com"}, headers={"x-real": ip})


async def test_the_limiter_service_decides(make_client, store):
    keys = []

    def deny(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/check"
        keys.append(request.content.decode())
        return httpx.Response(200, json={"allowed": False, "retry_after": 4.2})

    client = make_client(CreateLimiter(store, "s", remote=remote(deny)), client_ip_header="x-real")
    r = await create(client)
    assert r.status_code == 429 and r.headers["retry-after"] == "4"
    await create(client, "2.2.2.2")
    assert keys[0] != keys[1]  # one budget per visitor
    assert "1.1.1.1" not in keys[0]  # and no address leaves the app


@pytest.mark.parametrize("answer", ["down", "nonsense"])
async def test_the_built_in_limit_takes_over(make_client, store, answer):
    def broken(request: httpx.Request) -> httpx.Response:
        if answer == "down":
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json=["?"])

    client = make_client(CreateLimiter(store, "s", limit=2, remote=remote(broken)), client_ip_header="x-real")
    assert [(await create(client)).status_code for _ in range(3)] == [201, 201, 429]
    assert (await create(client, "2.2.2.2")).status_code == 201


async def test_the_limit_holds_without_redis_too(make_client, store, clock):
    down = Down(store)
    client = make_client(CreateLimiter(down, "s", limit=2, window=60), store_override=down)
    assert [(await create(client)).status_code for _ in range(3)] == [201, 201, 429]
    clock.advance(60)
    assert (await create(client)).status_code == 201


async def test_everyone_together_has_a_daily_limit(make_client, store):
    client = make_client(CreateLimiter(store, "s", limit=20, per_day=2), client_ip_header="x-real")
    codes = [(await create(client, f"1.1.1.{i}")) for i in range(3)]
    assert [r.status_code for r in codes] == [201, 201, 429]
    assert "tomorrow" in codes[-1].json()["error"]


async def test_a_forwarded_address_is_not_believed(make_client, store):
    client = make_client(CreateLimiter(store, "s", limit=1))
    for i, expected in enumerate([201, 429]):
        r = await client.post(
            "/api/links", json={"url": "https://example.com"}, headers={"x-forwarded-for": f"6.6.6.{i}"}
        )
        assert r.status_code == expected


# ---------- Bad input ----------


@pytest.mark.parametrize(
    "body",
    [
        '{"url": NaN}',
        '{"url": "http://[::1"}',
        '{"url": "https://example.com/\\ud800"}',
        '{"url": "https://example.com", "alias": "\\ud800abc"}',
        '{"url": 5}',
        "{}",
        "[]",
        "not json",
        '{"url": "https://example.com/' + "a" * 5000 + '"}',
    ],
)
async def test_bad_input_gets_an_explanation(client, body):
    r = await client.post("/api/links", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422 and r.json()["error"]


@pytest.mark.parametrize("code", ["a%00b", "a%0A", "%ED%A0%80", "x" * 50, "a.b"])
async def test_impossible_codes_are_not_found(client, code):
    assert (await client.get(f"/{code}")).status_code == 404
    assert (await client.get(f"/api/links/{code}/stats")).status_code == 404
    r = await client.delete(f"/api/links/{code}", headers={"authorization": "Bearer x"})
    assert r.status_code == 404


# ---------- Settings ----------


def test_settings(monkeypatch):
    for name in ("DATABASE_URL", "POSTGRES_URL", "SECRET_KEY", "RUN_WORKER", "CREATE_LIMIT"):
        monkeypatch.delenv(name, raising=False)
    assert Settings.from_env().secret_key == DEV_SECRET
    # With a real database and no key, never the public one.
    monkeypatch.setenv("POSTGRES_URL", "postgres://u:p@host/db")
    key = Settings.from_env().secret_key
    assert key != DEV_SECRET and key == Settings.from_env().secret_key
    monkeypatch.setenv("SECRET_KEY", "mine")
    assert Settings.from_env().secret_key == "mine"
    monkeypatch.setenv("RUN_WORKER", "off")
    assert Settings.from_env().run_worker is False
    for name, bad in (("RUN_WORKER", "maybe"), ("CREATE_LIMIT", "many"), ("CREATE_LIMIT", "-1")):
        monkeypatch.setenv(name, bad)
        with pytest.raises(ValueError, match=name):
            Settings.from_env()
        monkeypatch.delenv(name)
