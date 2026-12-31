"""Cache + click-event queue + metrics, on Redis or in memory.

The redirect hot path is `resolve()`. On Redis it's one Lua script that, in a
single round trip, reads the cached link, records the click on a stream, and
bumps the metrics counters. A cache miss costs one more round trip after the
database lookup.

Cache values are "<link id>\\n<url>". An empty string is a negative entry:
"this code doesn't exist", so floods of requests for made-up codes don't
reach the database.

Who may overwrite what matters when several instances share the cache:
  - filling after a miss never overwrites (SET NX), so an instance that read the
    database just before a delete can't bring the deleted link back;
  - creating a link overwrites a negative entry (`put`);
  - deleting one leaves a negative entry behind (`bury`).
"""

import asyncio
import logging
import math
import os
import socket
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

import redis.asyncio as redis
from redis.exceptions import ResponseError

from .db import ClickEvent

log = logging.getLogger("shortener.store")

STREAM = "clicks"
GROUP = "aggregator"
METRICS = "metrics"
# Bound the stream if the worker is down for a long time: oldest events are
# dropped rather than letting Redis run out of memory.
STREAM_MAXLEN = 100_000
CONSUMER_IDLE = 3600.0  # seconds after which a consumer with nothing pending is removed

RESOLVE = """
local v = redis.call('GET', KEYS[1])
if not v then
  redis.call('HINCRBY', KEYS[3], 'cache_miss', 1)
  return false
end
if v == '' then
  redis.call('HINCRBY', KEYS[3], 'negative_hit', 1)
  return ''
end
local nl = string.find(v, '\\n', 1, true)
redis.call('XADD', KEYS[2], 'MAXLEN', '~', ARGV[4], '*',
  'link', string.sub(v, 1, nl - 1), 'ts', ARGV[1], 'ref', ARGV[2], 'dev', ARGV[3])
redis.call('HINCRBY', KEYS[3], 'cache_hit', 1)
return v
"""

Batch = list[tuple[str, ClickEvent]]


class NotFound:
    """Sentinel: the code is known not to exist (negative cache hit)."""


NOT_FOUND = NotFound()


@dataclass(frozen=True)
class Resolved:
    link_id: int
    url: str


def _cache_key(code: str) -> str:
    return f"link:{code}"


def _pack(link: Resolved) -> str:
    return f"{link.link_id}\n{link.url}"


def _parse(value: str) -> Resolved:
    link_id, url = value.split("\n", 1)
    return Resolved(int(link_id), url)


def _event(fields: dict) -> ClickEvent:
    link_id, ts = int(fields["link"]), float(fields["ts"])
    if not 0 < link_id < 2**63 or not 0 <= ts < 2**40:  # also refuses nan and inf
        raise ValueError("out of range")
    return ClickEvent(link_id, ts, fields.get("ref", ""), fields.get("dev", ""))


class Counter:
    """Counts per key and time window, in this process only."""

    def __init__(self) -> None:
        self._counts: dict[str, tuple[int, float]] = {}

    def hit(self, key: str, window: float, now: float) -> int:
        if len(self._counts) >= 10_000:
            self._counts = {k: v for k, v in self._counts.items() if v[1] > now}
        bucket = math.floor(now / window)
        count = self._counts.get(f"{key}:{bucket}", (0, 0.0))[0] + 1
        self._counts[f"{key}:{bucket}"] = (count, (bucket + 1) * window)
        return count


class RedisStore:
    name = "redis"

    def __init__(
        self, client: redis.Redis, consumer: str | None = None, reader: redis.Redis | None = None
    ) -> None:
        self._r = client
        # The worker waits on Redis for new clicks, much longer than a redirect may
        # wait for an answer, so it needs its own connection and timeout.
        self._reader = reader or client
        self._resolve = client.register_script(RESOLVE)
        # The process id keeps two workers on one machine apart. In a container it's
        # the same after a restart, so a worker finds its own unfinished batch again.
        self.consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"

    @classmethod
    def from_url(cls, url: str) -> "RedisStore":
        # Blocking: with every connection busy, a request waits a moment for one. The
        # default pool raises instead, which looks like "Redis is down" under load.
        pool = redis.BlockingConnectionPool.from_url(
            url,
            max_connections=50,
            timeout=1.0,
            decode_responses=True,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
        )
        reader = redis.from_url(url, decode_responses=True, socket_timeout=40.0, socket_connect_timeout=2.0)
        return cls(redis.Redis.from_pool(pool), reader=reader)

    async def setup(self) -> None:
        try:
            await self._r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    # ---------- Redirects ----------

    async def resolve(self, code: str, ts: float, referrer: str, device: str) -> Resolved | NotFound | None:
        value = await self._resolve(
            keys=[_cache_key(code), STREAM, METRICS], args=[repr(ts), referrer, device, STREAM_MAXLEN]
        )
        if value is None:
            return None
        if value == "":
            return NOT_FOUND
        return _parse(value)

    async def remember(
        self, code: str, link: Resolved, ttl: int, ts: float, referrer: str, device: str
    ) -> None:
        """After a cache miss found the link in the database: cache it and record the click."""
        async with self._r.pipeline(transaction=False) as p:
            p.set(_cache_key(code), _pack(link), ex=ttl, nx=True)
            p.xadd(
                STREAM,
                {"link": link.link_id, "ts": repr(ts), "ref": referrer, "dev": device},
                maxlen=STREAM_MAXLEN,
                approximate=True,
            )
            await p.execute()

    async def remember_missing(self, code: str, ttl: int) -> None:
        await self._r.set(_cache_key(code), "", ex=ttl, nx=True)

    async def put(self, code: str, link: Resolved, ttl: int) -> None:
        """A new link: replaces a "doesn't exist" entry left by an earlier visit."""
        await self._r.set(_cache_key(code), _pack(link), ex=ttl)

    async def bury(self, code: str, ttl: int) -> None:
        """A deleted link: visits stop now, and a slow cache fill can't undo it."""
        await self._r.set(_cache_key(code), "", ex=ttl)

    # ---------- Click queue ----------

    async def _read(self, command: Callable) -> object:
        try:
            return await command()
        except ResponseError as e:
            # Redis came back empty (a restart without persistence, a flush): the
            # consumer group has to be created again, or nothing is ever counted.
            if "NOGROUP" not in str(e):
                raise
            log.warning("consumer group is gone; creating it again")
            await self.setup()
            return None

    async def _events(self, entries: list) -> Batch:
        batch, bad = [], []
        for eid, fields in entries:
            try:
                batch.append((eid, _event(fields)))
            except (KeyError, TypeError, ValueError):
                bad.append(eid)  # unreadable, or already trimmed from the stream
        if bad:
            # One bad entry must not hold back the good ones forever.
            log.warning("dropping %d unreadable click events", len(bad))
            await self._done(bad, counted=0)
        return batch

    async def next_batch(self, count: int, block: float, pending: bool = False) -> Batch:
        """New events, or with pending=True this consumer's own unacknowledged ones.
        Waits up to `block` seconds for a first one; 0 doesn't wait."""
        resp = await self._read(
            lambda: self._reader.xreadgroup(
                GROUP,
                self.consumer,
                {STREAM: "0" if pending else ">"},
                count=count,
                # Redis reads BLOCK 0 as "wait forever".
                block=None if pending else int(block * 1000) or None,
            )
        )
        return await self._events([e for _, entries in resp or [] for e in entries])

    async def claim_stale(self, count: int, min_idle: float = 60.0) -> Batch:
        """Take over events another consumer read but never acknowledged (it crashed)."""
        resp = await self._read(
            lambda: self._reader.xautoclaim(
                STREAM, GROUP, self.consumer, min_idle_time=int(min_idle * 1000), start_id="0-0", count=count
            )
        )
        return await self._events(resp[1] if resp else [])

    async def _done(self, ids: list[str], counted: int) -> None:
        async with self._r.pipeline(transaction=False) as p:
            p.xack(STREAM, GROUP, *ids)
            p.xdel(STREAM, *ids)
            p.hincrby(METRICS, "processed", counted)
            p.hset(METRICS, "worker_seen", repr(time.time()))
            await p.execute()

    async def ack(self, ids: list[str]) -> None:
        await self._done(ids, counted=len(ids))

    async def heartbeat(self) -> None:
        await self._r.hset(METRICS, "worker_seen", repr(time.time()))

    async def tidy(self) -> None:
        """Forget consumers that are long gone and have nothing pending."""
        for c in await self._read(lambda: self._r.xinfo_consumers(STREAM, GROUP)) or []:
            if c["name"] != self.consumer and not c["pending"] and c["idle"] > CONSUMER_IDLE * 1000:
                await self._r.xgroup_delconsumer(STREAM, GROUP, c["name"])

    # ---------- Everything else ----------

    async def hit(self, key: str, window: float, now: float) -> int:
        """How many times `key` was hit in the current time window, this one included."""
        name = f"limit:{key}:{math.floor(now / window)}"
        async with self._r.pipeline(transaction=False) as p:
            p.set(name, 0, ex=math.ceil(window) + 1, nx=True)
            p.incr(name)
            return (await p.execute())[1]

    async def metrics(self) -> dict[str, float]:
        async with self._r.pipeline(transaction=False) as p:
            p.hgetall(METRICS)
            p.xlen(STREAM)  # counted events are deleted, so what's left is the backlog
            raw, backlog = await p.execute()
        return {k: float(v) for k, v in raw.items()} | {"backlog": backlog}

    async def ping(self) -> bool:
        try:
            return bool(await self._r.ping())
        except Exception:
            return False

    async def close(self) -> None:
        await self._r.aclose()
        if self._reader is not self._r:
            await self._reader.aclose()


class MemoryStore:
    """Same behaviour in one process. Fine for local dev and tests, not for more than one instance."""

    name = "memory"

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._cache: dict[str, tuple[str, float]] = {}
        self._queue: deque[tuple[str, ClickEvent]] = deque(maxlen=STREAM_MAXLEN)
        self._pending: dict[str, ClickEvent] = {}
        self._arrived = asyncio.Event()
        self._metrics: dict[str, float] = {}
        self._counter = Counter()
        self._seq = 0
        self.consumer = "local"

    def _incr(self, field: str, n: float = 1) -> None:
        self._metrics[field] = self._metrics.get(field, 0) + n

    def _enqueue(self, event: ClickEvent) -> None:
        self._seq += 1
        self._queue.append((str(self._seq), event))  # full: drops the oldest, like Redis MAXLEN
        self._arrived.set()

    def _get(self, code: str) -> str | None:
        value, expires = self._cache.get(code, (None, 0.0))
        return value if expires > self._clock() else None

    def _set(self, code: str, value: str, ttl: int, nx: bool = False) -> None:
        if nx and self._get(code) is not None:
            return
        if len(self._cache) >= 50_000:  # made-up codes must not fill the memory
            now = self._clock()
            self._cache = {k: v for k, v in self._cache.items() if v[1] > now and v[0]}
        self._cache[code] = (value, self._clock() + ttl)

    async def setup(self) -> None:
        pass

    async def resolve(self, code: str, ts: float, referrer: str, device: str) -> Resolved | NotFound | None:
        value = self._get(code)
        if value is None:
            self._incr("cache_miss")
            return None
        if value == "":
            self._incr("negative_hit")
            return NOT_FOUND
        link = _parse(value)
        self._enqueue(ClickEvent(link.link_id, ts, referrer, device))
        self._incr("cache_hit")
        return link

    async def remember(
        self, code: str, link: Resolved, ttl: int, ts: float, referrer: str, device: str
    ) -> None:
        self._set(code, _pack(link), ttl, nx=True)
        self._enqueue(ClickEvent(link.link_id, ts, referrer, device))

    async def remember_missing(self, code: str, ttl: int) -> None:
        self._set(code, "", ttl, nx=True)

    async def put(self, code: str, link: Resolved, ttl: int) -> None:
        self._set(code, _pack(link), ttl)

    async def bury(self, code: str, ttl: int) -> None:
        self._set(code, "", ttl)

    async def next_batch(self, count: int, block: float, pending: bool = False) -> Batch:
        if pending:
            return list(self._pending.items())[:count]
        if not self._queue and block:
            self._arrived.clear()
            try:
                await asyncio.wait_for(self._arrived.wait(), timeout=block)
            except TimeoutError:
                return []
        batch = [self._queue.popleft() for _ in range(min(count, len(self._queue)))]
        self._pending.update(batch)
        return batch

    async def claim_stale(self, count: int, min_idle: float = 60.0) -> Batch:
        return []

    async def ack(self, ids: list[str]) -> None:
        for eid in ids:
            self._pending.pop(eid, None)
        self._incr("processed", len(ids))
        self._metrics["worker_seen"] = time.time()

    async def heartbeat(self) -> None:
        self._metrics["worker_seen"] = time.time()

    async def tidy(self) -> None:
        pass

    async def hit(self, key: str, window: float, now: float) -> int:
        return self._counter.hit(key, window, now)

    async def metrics(self) -> dict[str, float]:
        return self._metrics | {"backlog": len(self._queue) + len(self._pending)}

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        pass


__all__ = ["NOT_FOUND", "Counter", "MemoryStore", "NotFound", "RedisStore", "Resolved"]
