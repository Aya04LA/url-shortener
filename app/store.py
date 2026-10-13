"""Cache + click-event queue + metrics, on Redis or in memory.

The redirect hot path is `resolve()`. On Redis it's one Lua script that, in a
single round trip, reads the cached link, records the click on a stream, and
bumps the metrics counters. A cache miss costs one more round trip after the
database lookup.

Cache values are "<link id>\\n<url>". An empty string is a negative entry:
"this code doesn't exist", so floods of requests for made-up codes don't
reach the database.
"""

import asyncio
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass

import redis.asyncio as redis
from redis.exceptions import ResponseError

from .db import ClickEvent

STREAM = "clicks"
GROUP = "aggregator"
METRICS = "metrics"
# Bound the stream if the worker is down for a long time: oldest events are
# dropped rather than letting Redis run out of memory.
STREAM_MAXLEN = 100_000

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
redis.call('HINCRBY', KEYS[3], 'enqueued', 1)
return v
"""


class NotFound:
    """Sentinel: the code is known not to exist (negative cache hit)."""


NOT_FOUND = NotFound()


@dataclass(frozen=True)
class Resolved:
    link_id: int
    url: str


def _cache_key(code: str) -> str:
    return f"link:{code}"


def _parse(value: str) -> Resolved:
    link_id, url = value.split("\n", 1)
    return Resolved(int(link_id), url)


class RedisStore:
    name = "redis"

    def __init__(self, client: redis.Redis, consumer: str | None = None) -> None:
        self._r = client
        self._resolve = client.register_script(RESOLVE)
        self.consumer = consumer or socket.gethostname()

    @classmethod
    def from_url(cls, url: str) -> "RedisStore":
        return cls(redis.from_url(url, decode_responses=True, socket_timeout=1.0, socket_connect_timeout=1.0))

    async def setup(self) -> None:
        try:
            await self._r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def resolve(self, code: str, ts: float, referrer: str, device: str) -> Resolved | NotFound | None:
        value = await self._resolve(
            keys=[_cache_key(code), STREAM, METRICS], args=[repr(ts), referrer, device, STREAM_MAXLEN]
        )
        if value is None:
            return None
        if value == "":
            return NOT_FOUND
        return _parse(value)

    async def remember(self, code: str, link: Resolved, ttl: int, ts: float, referrer: str, device: str) -> None:
        """After a cache miss found the link in the database: cache it and record the click."""
        async with self._r.pipeline(transaction=False) as p:
            p.set(_cache_key(code), f"{link.link_id}\n{link.url}", ex=ttl)
            p.xadd(
                STREAM,
                {"link": link.link_id, "ts": repr(ts), "ref": referrer, "dev": device},
                maxlen=STREAM_MAXLEN,
                approximate=True,
            )
            p.hincrby(METRICS, "enqueued", 1)
            await p.execute()

    async def remember_missing(self, code: str, ttl: int) -> None:
        await self._r.set(_cache_key(code), "", ex=ttl)

    async def forget(self, code: str) -> None:
        await self._r.delete(_cache_key(code))

    async def next_batch(self, count: int, block: float, pending: bool = False) -> list[tuple[str, ClickEvent]]:
        """New events, or with pending=True this consumer's own unacknowledged ones."""
        resp = await self._r.xreadgroup(
            GROUP,
            self.consumer,
            {STREAM: "0" if pending else ">"},
            count=count,
            block=None if pending else int(block * 1000),
        )
        return [(eid, _event(fields)) for _, entries in resp or [] for eid, fields in entries if fields]

    async def claim_stale(self, count: int, min_idle: float = 60.0) -> list[tuple[str, ClickEvent]]:
        """Take over events another consumer read but never acknowledged (it crashed)."""
        resp = await self._r.xautoclaim(
            STREAM, GROUP, self.consumer, min_idle_time=int(min_idle * 1000), start_id="0-0", count=count
        )
        entries = resp[1] if resp else []
        return [(eid, _event(fields)) for eid, fields in entries if fields]

    async def ack(self, ids: list[str]) -> None:
        async with self._r.pipeline(transaction=False) as p:
            p.xack(STREAM, GROUP, *ids)
            p.xdel(STREAM, *ids)
            p.hincrby(METRICS, "processed", len(ids))
            p.hset(METRICS, "worker_seen", repr(time.time()))
            await p.execute()

    async def heartbeat(self) -> None:
        await self._r.hset(METRICS, "worker_seen", repr(time.time()))

    async def metrics(self) -> dict[str, float]:
        raw = await self._r.hgetall(METRICS)
        return {k: float(v) for k, v in raw.items()}

    async def ping(self) -> bool:
        try:
            return bool(await self._r.ping())
        except Exception:
            return False

    async def close(self) -> None:
        await self._r.aclose()


def _event(fields: dict) -> ClickEvent:
    return ClickEvent(int(fields["link"]), float(fields["ts"]), fields.get("ref", ""), fields.get("dev", ""))


class MemoryStore:
    """Same behaviour in one process. Fine for local dev and tests, not for more than one instance."""

    name = "memory"

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._cache: dict[str, tuple[str, float]] = {}
        self._queue: asyncio.Queue[tuple[str, ClickEvent]] = asyncio.Queue(maxsize=STREAM_MAXLEN)
        self._metrics: dict[str, float] = {}
        self._seq = 0
        self.consumer = "local"

    def _incr(self, field: str, n: float = 1) -> None:
        self._metrics[field] = self._metrics.get(field, 0) + n

    def _enqueue(self, event: ClickEvent) -> None:
        self._seq += 1
        if self._queue.full():  # same trade-off as Redis MAXLEN: drop the oldest
            self._queue.get_nowait()
        self._queue.put_nowait((str(self._seq), event))
        self._incr("enqueued")

    async def setup(self) -> None:
        pass

    async def resolve(self, code: str, ts: float, referrer: str, device: str) -> Resolved | NotFound | None:
        entry = self._cache.get(code)
        if entry is None or entry[1] <= self._clock():
            self._cache.pop(code, None)
            self._incr("cache_miss")
            return None
        if entry[0] == "":
            self._incr("negative_hit")
            return NOT_FOUND
        link = _parse(entry[0])
        self._enqueue(ClickEvent(link.link_id, ts, referrer, device))
        self._incr("cache_hit")
        return link

    async def remember(self, code: str, link: Resolved, ttl: int, ts: float, referrer: str, device: str) -> None:
        self._cache[code] = (f"{link.link_id}\n{link.url}", self._clock() + ttl)
        self._enqueue(ClickEvent(link.link_id, ts, referrer, device))

    async def remember_missing(self, code: str, ttl: int) -> None:
        self._cache[code] = ("", self._clock() + ttl)

    async def forget(self, code: str) -> None:
        self._cache.pop(code, None)

    async def next_batch(self, count: int, block: float, pending: bool = False) -> list[tuple[str, ClickEvent]]:
        if pending:  # events are removed when read, so there is never anything to retry
            return []
        batch = []
        try:
            batch.append(await asyncio.wait_for(self._queue.get(), timeout=block))
        except TimeoutError:
            return []
        while len(batch) < count and not self._queue.empty():
            batch.append(self._queue.get_nowait())
        return batch

    async def claim_stale(self, count: int, min_idle: float = 60.0) -> list[tuple[str, ClickEvent]]:
        return []

    async def ack(self, ids: list[str]) -> None:
        self._incr("processed", len(ids))
        self._metrics["worker_seen"] = time.time()

    async def heartbeat(self) -> None:
        self._metrics["worker_seen"] = time.time()

    async def metrics(self) -> dict[str, float]:
        return dict(self._metrics)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        pass


__all__ = ["NOT_FOUND", "MemoryStore", "NotFound", "RedisStore", "Resolved"]
