import pytest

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
    if not isinstance(store, RedisStore):
        pytest.skip("the memory store is at-most-once by design (dev only)")
    code = await click_once(client)

    async def db_down(events):
        raise ConnectionError("database unavailable")

    worker = Aggregator(store, db, claim_every=float("inf"))
    monkeypatch.setattr(db, "apply_clicks", db_down)
    with pytest.raises(ConnectionError):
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

    from sqlalchemy import func, select

    from app.db import ClickMinute

    async with db.session() as s:
        rows = await s.scalar(select(func.count()).select_from(ClickMinute))
    assert rows == 1  # 50 clicks in one minute = one row, not fifty
