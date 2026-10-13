"""Link creation is rate limited by the Rate Limiter Lab service (project #1).

It calls that service's POST /v1/check over HTTP. If the service is slow or
down, creation is allowed (fail-open): an outage of a supporting service
shouldn't take the shortener down with it.
"""

import logging
from dataclasses import dataclass

import httpx

log = logging.getLogger("shortener.ratelimit")


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    retry_after: float = 0.0
    checked: bool = True  # False when no limiter is configured or it couldn't be reached


class RateLimitClient:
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

    async def check(self, key: str) -> Verdict:
        try:
            r = await self._http.post("/v1/check", json={"key": key, **self._rule})
            r.raise_for_status()
            body = r.json()
            return Verdict(bool(body.get("allowed", True)), float(body.get("retry_after", 0.0)))
        except (httpx.HTTPError, ValueError) as e:
            log.warning("rate limiter unavailable, allowing request: %s", e)
            return Verdict(True, checked=False)

    async def close(self) -> None:
        await self._http.aclose()


class NoLimit:
    async def check(self, key: str) -> Verdict:
        return Verdict(True, checked=False)

    async def close(self) -> None:
        pass
