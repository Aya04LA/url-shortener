import asyncio
import os

import pytest
from sqlalchemy import func, select

from app.db import BadEvent, ClickEvent, ClickMinute, DatabaseUnavailable
from app.store import RedisStore
from app.worker import Aggregator

from .test_api import shorten


async def click_once(client) -> str:
    code = (await shorten(client))["code"]
    await client.get(f"/{code}")
    return code


async def test_crashed_workers_events_are_reclaimed(client, store, db):
    if not isinstance(store, RedisStore):
        pytest.skip("the memory store has a single consumer; nothing to reclaim")
    code = await click_once(client)

    taken = await store.next_batch(10, block=0.1)  # read by "test"... which then crashes
    assert len(taken) == 1

    replacement = RedisStore(store._r, consumer="replacement")
    assert await Aggregator(replacement, db, claim_every=0, claim_idle=0).run_once(block=0.1) == 1
    assert (await client.get(f"/api/links/{code}/stats")).json()["total"] == 1


async def test_failed_batch_is_not_acknowledged(client, store, db, monkeypatch):
    code = await click_once(client)

    async def db_down(events):
        raise DatabaseUnavailable("down")

    worker = Aggregator(store, db, claim_every=float("inf"))
    monkeypatch.setattr(db, "apply_clicks", db_down)
    with pytest.raises(DatabaseUnavailable):
        await worker.run_once(block=0.1)
    monkeypatch.undo()

    # The event is still pending, and the same worker retries it on its next run.
    assert (await client.get("/api/system")).json()["queue_backlog"] == 1
    assert await worker.run_once(block=0.1) == 1
    assert (await client.get(f"/api/links/{code}/stats")).json()["total"] == 1


async def test_batches_fold_many_clicks_into_few_rows(client, aggregator, db):
    code = await click_once(client)
    for _ in range(49):
        await client.get(f"/{code}")
    assert await aggregator.run_once(block=0.1) == 50

    async with db.session() as s:
        rows = await s.scalar(select(func.count()).select_from(ClickMinute))
    assert rows == 1  # 50 clicks in one minute = one row, not fifty


async def stats(client, code) -> dict:
    return (await client.get(f"/api/links/{code}/stats")).json()


async def test_a_second_batch_adds_to_the_first(client, aggregator):
    code = await click_once(client)
    assert await aggregator.run_once(block=0.1) == 1
    for _ in range(2):
        await client.get(f"/{code}")
    assert await aggregator.run_once(block=0.1) == 2
    result = await stats(client, code)
    assert result["total"] == 3
    assert result["last_60m"][-1] == 3 and result["last_24h"][-1] == 3
    assert result["referrers"] == [{"value": "direct", "count": 3}]
    assert [d["count"] for d in result["devices"]] == [3]


async def test_counting_goes_on_after_redis_came_back_empty(client, store, aggregator):
    if not isinstance(store, RedisStore):
        pytest.skip("Redis only")
    await click_once(client)
    await aggregator.run_once(block=0.1)
    await store._r.flushdb()  # like a restart without persistence: the consumer group is gone
    code = await click_once(client)
    assert await aggregator.run_once(block=0.1) == 0  # notices, and creates the group again
    assert await aggregator.run_once(block=0.1) == 1
    assert (await stats(client, code))["total"] == 1


async def test_unreadable_events_do_not_hold_back_the_others(client, store, aggregator):
    if not isinstance(store, RedisStore):
        pytest.skip("Redis only")
    code = await click_once(client)
    for bad in (
        {"link": "abc", "ts": "1"},
        {"link": "1", "ts": "nan"},
        {"link": "9" * 30, "ts": "1"},
        {"x": "y"},
    ):
        await store._r.xadd("clicks", bad)
    await client.get(f"/{code}")
    await aggregator.run_once(block=0.1)
    assert (await stats(client, code))["total"] == 2
    assert (await store.metrics())["backlog"] == 0


async def test_a_value_the_database_refuses_only_costs_that_click(client, store, db, aggregator, monkeypatch):
    code = await click_once(client)
    await client.get(f"/{code}", headers={"referer": "https://refused.example"})
    await client.get(f"/{code}")
    apply = db.apply_clicks

    async def picky(events):
        if any(e.referrer == "refused.example" for e in events):
            raise BadEvent("no")
        return await apply(events)

    monkeypatch.setattr(db, "apply_clicks", picky)
    assert await aggregator.run_once(block=0.1) == 3
    assert (await stats(client, code))["total"] == 2
    assert (await store.metrics())["backlog"] == 0


async def test_a_click_from_a_server_whose_clock_is_ahead(client, aggregator, clock):
    code = await click_once(client)
    clock.advance(-120)
    await aggregator.run_once(block=0.1)
    assert (await stats(client, code))["last_60m"][-1] == 1


async def test_stopping_the_worker_finishes_the_batch_it_holds(client, store, db, aggregator, monkeypatch):
    code = await click_once(client)
    started, apply = asyncio.Event(), db.apply_clicks

    async def slow(events):
        result = await apply(events)
        started.set()
        await asyncio.sleep(0.05)  # committed, not acknowledged yet
        return result

    monkeypatch.setattr(db, "apply_clicks", slow)
    task = asyncio.create_task(aggregator.run_forever())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await store.metrics())["backlog"] == 0
    assert (await stats(client, code))["total"] == 1


async def test_workers_with_the_same_links_do_not_block_each_other(client, db):
    codes = [(await shorten(client))["code"] for _ in range(5)]
    ids = [(await db.get_link(c)).id for c in codes]
    orders = [ids, ids[::-1]] * 5
    await asyncio.gather(
        *(
            db.apply_clicks([ClickEvent(i, 1_800_000_000.0, f"r{n}", "bot") for i in o])
            for n, o in enumerate(orders)
        )
    )
    assert [(await stats(client, c))["total"] for c in codes] == [10] * 5


async def test_an_idle_worker_waits_without_errors(store):
    """The connection's own timeout has to be longer than the time it waits for clicks."""
    url = os.environ.get("REDIS_TEST_URL")
    if not url or not isinstance(store, RedisStore):
        pytest.skip("needs a real Redis")
    real = RedisStore.from_url(url)
    try:
        assert real._reader.connection_pool.connection_kwargs["socket_timeout"] > 20
        assert await real.next_batch(10, block=1.5) == []
    finally:
        await real.close()


async def test_old_rows_are_pruned(client, db, aggregator, clock):
    code = await click_once(client)
    await aggregator.run_once(block=0.1)
    clock.advance(3 * 86_400)
    await db.prune()
    async with db.session() as s:
        assert await s.scalar(select(func.count()).select_from(ClickMinute)) == 0
    assert (await stats(client, code))["total"] == 1  # the total stays


async def test_clicks_are_counted_when_someone_looks(make_client):
    """For hosts without a background worker, such as Vercel."""
    client = make_client(drain_on_read=True)
    code = await click_once(client)
    assert (await stats(client, code))["total"] == 1
    await client.get(f"/{code}")
    assert (await client.get("/api/system")).json()["queue_backlog"] == 0


async def test_late_clicks_on_a_deleted_link_leave_nothing_behind(client, store, db, aggregator):
    kept, gone = await click_once(client), await shorten(client)
    await client.get(f"/{gone['code']}")
    await client.delete(
        f"/api/links/{gone['code']}", headers={"authorization": f"Bearer {gone['manage_token']}"}
    )
    assert await aggregator.run_once(block=0.1) == 2
    async with db.session() as s:
        assert await s.scalar(select(func.count()).select_from(ClickMinute)) == 1
    assert (await stats(client, kept))["total"] == 1


async def test_an_idle_worker_shows_it_is_alive(client, aggregator):
    assert (await client.get("/api/system")).json()["worker_last_seen"] is None
    await aggregator.run_once(block=0.1)
    assert (await client.get("/api/system")).json()["worker_last_seen"] < 5
