"""Click aggregator: drains the event stream into Postgres in batches.

Runs inside the web process by default (RUN_WORKER=true), or on its own:
    python -m app.worker
Several workers can run at once; the Redis consumer group gives each event to
exactly one of them.

Delivery is at-least-once. Events are acknowledged after the database commit,
so a crash between the two re-delivers the batch, which is then counted
twice. See the README for the trade-off and how to make it exactly-once.
"""

import asyncio
import logging
import time

from .db import Database

log = logging.getLogger("shortener.worker")


class Aggregator:
    def __init__(
        self,
        store,
        db: Database,
        batch_size: int = 500,
        claim_every: float = 30.0,
        claim_idle: float = 60.0,
    ) -> None:
        self.store = store
        self.db = db
        self.batch_size = batch_size
        self.claim_every = claim_every
        self.claim_idle = claim_idle
        self._last_claim = 0.0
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

    async def run_once(self, block: float = 1.0) -> int:
        """Process at most one batch. Returns the number of events consumed."""
        batch = await self._next(block)
        if not batch:
            await self.store.heartbeat()
            return 0
        try:
            await self.db.apply_clicks([event for _, event in batch])
        except Exception:
            self._retry_own = True  # unacknowledged, so the next run retries this batch
            raise
        await self.store.ack([eid for eid, _ in batch])
        return len(batch)

    async def run_forever(self, stop: asyncio.Event) -> None:
        log.info("aggregator started (consumer=%s)", getattr(self.store, "consumer", "?"))
        while not stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                # Unacknowledged events stay pending and are retried (or claimed
                # by another worker), so backing off loses nothing.
                log.exception("aggregator batch failed; retrying")
                await asyncio.sleep(1.0)


async def main() -> None:
    from .main import build_services

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings, db, store, _ = build_services()
    await db.create_schema()
    await store.setup()
    stop = asyncio.Event()
    try:
        await Aggregator(store, db).run_forever(stop)
    finally:
        await store.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
