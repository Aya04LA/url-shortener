"""How many links one visitor, and everyone together, may create.

Per visitor, the Rate Limiter Lab service (project #1) decides when it's
configured: this calls its POST /v1/check over HTTP. Without it, or while it
can't be reached, a simple counter per time window takes over, kept in the shared
store, or in this process if that's down too. An outage of a supporting service
shouldn't take the shortener down, and shouldn't open the door to spam either.

Visitors are identified by a keyed hash, so no IP address is stored or sent on.
"""

import hashlib
import logging
from dataclasses import dataclass

import httpx

from .store import Counter

log = logging.getLogger("shortener.ratelimit")

DAY = 86_400.0


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    retry_after: float = 0.0
    everyone: bool = False  # the limit for all visitors together was reached


class RateLimitClient:
    """Rate Limiter Lab over HTTP. Returns None when it can't answer."""

    def __init__(
        self,
        base_url: str,
        limit: int,
        window: float,
        timeout: float = 0.3,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport)
        self._rule = {"algorithm": "token_bucket", "limit": limit, "window": window}

    async def check(self, key: str) -> Verdict | None:
        try:
            r = await self._http.post("/v1/check", json={"key": key, **self._rule})
            r.raise_for_status()
            body = r.json()
            return Verdict(bool(body["allowed"]), float(body.get("retry_after") or 0.0))
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("rate limiter unavailable, using the built-in limit: %s", e)
            return None

    async def close(self) -> None:
        await self._http.aclose()


class CreateLimiter:
    def __init__(
        self,
        store,
        secret: str,
        limit: int = 20,
        window: float = 60.0,
        per_day: int = 0,
        remote: RateLimitClient | None = None,
    ) -> None:
        self._store = store
        self._secret = hashlib.sha256(secret.encode()).digest()
        self._limit, self._window, self._per_day = limit, window, per_day
        self._remote = remote
        self._local = Counter()

    async def _hit(self, key: str, window: float, now: float) -> int:
        try:
            return await self._store.hit(key, window, now)
        except Exception:
            return self._local.hit(key, window, now)

    async def check(self, ip: str, now: float) -> Verdict:
        visitor = hashlib.blake2b(ip.encode(), key=self._secret, digest_size=12).hexdigest()
        verdict = await self._remote.check(f"shorten:{visitor}") if self._remote else None
        if verdict is None and self._limit:
            count = await self._hit(f"ip:{visitor}", self._window, now)
            verdict = Verdict(count <= self._limit, self._window - now % self._window)
        if verdict and not verdict.allowed:
            return verdict
        if self._per_day and await self._hit("all", DAY, now) > self._per_day:
            return Verdict(False, DAY - now % DAY, everyone=True)
        return Verdict(True)

    async def close(self) -> None:
        if self._remote:
            await self._remote.close()
