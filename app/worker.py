"""Click aggregator: drains the event stream into Postgres in batches.

Three ways to run it:
  - inside the web process (RUN_WORKER=true, the default);
  - on its own: python -m app.worker
  - on hosts that only run code during a request, such as Vercel, a batch is
    processed when someone looks at the numbers (DRAIN_ON_READ=true).
Several workers can run at once; the Redis consumer group gives each event to
exactly one of them.

Delivery is at-least-once. Events are acknowledged after the database commit,
so a crash between the two re-delivers the batch, which is then counted
twice. See the README for the trade-off and how to make it exactly-once.
"""

import asyncio
import contextlib
import logging
import signal
import time

from .db import BadEvent, Database

log = logging.getLogger("shortener.worker")


class Aggregator:
    def __init__(
        self,
        store,
        db: Database,
        batch_size: int = 500,
        claim_every: float = 60.0,
        claim_idle: float = 60.0,
        tidy_every: float = 3600.0,
    ) -> None:
        self.store = store
        self.db = db
        self.batch_size = batch_size
        self.claim_every = claim_every
        self.claim_idle = claim_idle
        self.tidy_every = tidy_every
        self._last_claim = float("-inf")
        self._last_tidy = float("-inf")
        self._draining = asyncio.Lock()
        # Start by re-reading our own unacknowledged events: a restart under the
        # same consumer name picks up exactly where the last run left off.
        self._retry_own = True

    async def _next(self, block: float):
        if self._retry_own:
            batch = await self.store.next_batch(self.batch_size, block, pending=True)
            if batch:
                return batch
            self._retry_own = False
        if time.monotonic() - self._last_claim >= self.claim_every:
            self._last_claim = time.monotonic()
            batch = await self.store.claim_stale(self.batch_size, self.claim_idle)
            if batch:
                return batch
        return await self.store.next_batch(self.batch_size, block)

    async def _count(self, batch) -> None:
        events = [event for _, event in batch]
        try:
            await self.db.apply_clicks(events)
        except BadEvent:
            # The database refuses something in this batch. Find it one by one, so
            # that the other clicks still count.
            for event in events:
                try:
                    await self.db.apply_clicks([event])
                except BadEvent:
                    log.warning("dropping a click the database refuses (link %s)", event.link_id)
        await self.store.ack([eid for eid, _ in batch])

    async def run_once(self, block: float = 1.0) -> int:
        """Process at most one batch. Returns the number of events consumed."""
        batch = await self._next(block)
        if not batch:
            await self.store.heartbeat()
            return 0
        # Shutting down between the commit and the acknowledgement would count this
        # batch twice, so a cancelled worker finishes the batch it holds.
        work = asyncio.ensure_future(self._count(batch))
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await work
            raise
        except Exception:
            self._retry_own = True  # unacknowledged, so the next run retries this batch
            raise
        return len(batch)

    async def tidy(self) -> None:
        """Once an hour: remove expired links, old minute rows and dead consumers."""
        if time.monotonic() - self._last_tidy < self.tidy_every:
            return
        self._last_tidy = time.monotonic()
        try:
            await self.db.prune()
            await self.store.tidy()
        except Exception:
            log.warning("tidying up failed; trying again in an hour", exc_info=True)

    async def drain(self, batches: int = 10) -> None:
        """Count what is waiting now, without waiting for more. Never raises."""
        if self._draining.locked():
            return
        async with self._draining:
            try:
                for _ in range(batches):
                    if await self.run_once(block=0) < self.batch_size:
                        break
                await self.tidy()
            except Exception as e:
                log.warning("couldn't count the waiting clicks: %s", e)

    async def run_forever(self) -> None:
        """Runs until cancelled."""
        log.info("aggregator started (consumer=%s)", self.store.consumer)
        delay = 1.0
        while True:
            try:
                # A new click ends the wait at once. Waiting long keeps an idle worker
                # cheap: hosted Redis plans count every command.
                await self.run_once(block=20.0)
                await self.tidy()
                delay = 1.0
            except Exception as e:
                # Unacknowledged events stay pending and are retried (or claimed
                # by another worker), so backing off loses nothing.
                log.warning("aggregator batch failed, retrying in %.0fs: %s: %s", delay, type(e).__name__, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)


async def main() -> None:
    from .config import Settings
    from .main import make_db, make_store

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    db, store = make_db(settings), make_store(settings)
    worker = asyncio.create_task(Aggregator(store, db).run_forever())
    # As the first process of a container Python would otherwise ignore SIGTERM and
    # be killed after ten seconds, possibly in the middle of a batch.
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):  # Windows
            asyncio.get_running_loop().add_signal_handler(sig, worker.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await worker
    await store.close()
    await db.close()


if __name__ == "__main__":
    asyncio.run(main())
