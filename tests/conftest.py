import os
from dataclasses import replace

import fakeredis
import httpx
import pytest
import redis.asyncio as redis

from app.config import Settings, database_settings
from app.db import Base, Database
from app.main import create_app
from app.ratelimit import CreateLimiter
from app.store import MemoryStore, RedisStore
from app.worker import Aggregator


class FakeClock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def db(tmp_path, clock):
    """SQLite by default; a real Postgres when DATABASE_TEST_URL is set, as in CI.
    The upsert SQL differs between the two, so CI must exercise Postgres."""
    url = os.environ.get("DATABASE_TEST_URL")
    if url:
        database = Database(*database_settings(url), clock=clock)
        async with database.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    else:
        database = Database(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", clock=clock)
    await database.create_schema()
    yield database
    await database.close()


@pytest.fixture(params=["memory", "redis"])
async def store(request, clock):
    """Every flow test runs on both stores. Redis is fakeredis (real Lua via lupa),
    or a real server when REDIS_TEST_URL is set, as in CI."""
    if request.param == "memory":
        s = MemoryStore(clock=clock)
    else:
        url = os.environ.get("REDIS_TEST_URL")
        if url:
            client = redis.from_url(url, decode_responses=True)
            await client.flushdb()
        else:
            client = fakeredis.FakeAsyncRedis(decode_responses=True)
        s = RedisStore(client, consumer="test")
    await s.setup()
    yield s
    await s.close()


@pytest.fixture
def settings() -> Settings:
    return Settings(database_url="unused", secret_key="test-secret", run_worker=False)


@pytest.fixture
def make_client(db, store, clock, settings):
    """Build an HTTP client for an app wired to the test db/store (and optional limiter)."""
    clients = []

    def make(limiter=None, store_override=None, **changes) -> httpx.AsyncClient:
        app = create_app(
            replace(settings, **changes),
            db,
            store_override or store,
            limiter or CreateLimiter(store, "test", limit=0),
            clock,
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return client

    yield make


@pytest.fixture
def client(make_client) -> httpx.AsyncClient:
    return make_client()


@pytest.fixture
def aggregator(store, db) -> Aggregator:
    return Aggregator(store, db, claim_every=float("inf"))
