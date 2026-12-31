import asyncio
import contextlib
import hmac
import logging
import re
import secrets
import socket
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .codes import CodeGenerator
from .config import Settings, database_settings
from .db import AliasTaken, Database, DatabaseUnavailable, Link, NotOwner
from .ratelimit import CreateLimiter, RateLimitClient
from .store import NOT_FOUND, MemoryStore, RedisStore, Resolved
from .urls import InvalidURL, classify_device, normalize_url, referrer_host, validate_alias
from .worker import Aggregator

log = logging.getLogger("shortener")

STATIC = Path(__file__).parent / "static"
INSTANCE = socket.gethostname()
CODE = re.compile(r"[A-Za-z0-9_-]{1,32}")
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


class CreateLink(BaseModel):
    url: str = Field(max_length=4096)
    alias: str | None = Field(default=None, max_length=64)


class Headers:
    """Which instance answered, and what the pages may load.

    Plain ASGI: `@app.middleware("http")` is shorter, but costs more on every request.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Served-By"] = INSTANCE
                headers["X-Content-Type-Options"] = "nosniff"
                path = scope["path"]
                if path.startswith("/static/"):
                    headers["Cache-Control"] = "no-cache"  # always ask whether it changed
                elif headers.get("content-type", "").startswith("text/html"):
                    headers.setdefault("Cache-Control", "no-cache")
                    if path not in ("/docs", "/redoc"):  # FastAPI's own pages load from a CDN
                        headers["Content-Security-Policy"] = CSP
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


def error(status: int, message: str, field: str | None = None, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": message, "field": field}, status_code=status, headers=headers)


def make_db(settings: Settings) -> Database:
    return Database(*database_settings(settings.database_url), link_days=settings.link_days)


def make_store(settings: Settings):
    return RedisStore.from_url(settings.redis_url) if settings.redis_url else MemoryStore()


def make_limiter(settings: Settings, store) -> CreateLimiter:
    remote = None
    if settings.rate_limiter_url:
        remote = RateLimitClient(settings.rate_limiter_url, settings.create_limit, settings.create_window)
    return CreateLimiter(
        store,
        settings.secret_key,
        settings.create_limit,
        settings.create_window,
        settings.create_per_day,
        remote,
    )


def create_app(
    settings: Settings | None = None,
    db: Database | None = None,
    store=None,
    limiter: CreateLimiter | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """Services default to what the environment configures; tests pass their own."""
    settings = settings or Settings.from_env()
    db = db if db is not None else make_db(settings)
    store = store if store is not None else make_store(settings)
    limiter = limiter if limiter is not None else make_limiter(settings, store)
    codes = CodeGenerator(settings.secret_key.encode())
    aggregator = Aggregator(store, db)
    lookups: dict[str, asyncio.Task] = {}  # database lookups under way, by code
    background: set[asyncio.Task] = set()
    last_complaint = float("-inf")
    uncounted = 0  # clicks this instance redirected while Redis was unreachable

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Neither has to be there yet: both are set up on first use as well.
        for name, setup in (("database", db.create_schema), ("cache", store.setup)):
            try:
                await setup()
            except Exception as e:
                log.error("%s not available at startup: %s: %s", name, type(e).__name__, e)
        worker = asyncio.create_task(aggregator.run_forever()) if settings.run_worker else None
        log.info("db=%s cache=%s worker=%s", db.name, store.name, bool(worker))
        yield
        for task in [t for t in (worker, *background) if t]:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await limiter.close()
        await store.close()
        await db.close()

    app = FastAPI(
        title="Snip",
        description="A URL shortener with a one-round-trip redirect path and asynchronous click analytics.",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    app.add_middleware(Headers)

    def base_url(request: Request) -> str:
        return settings.public_base_url or str(request.base_url).rstrip("/")

    def own_hosts(request: Request) -> set[str]:
        hosts = {(request.url.hostname or "").lower()}
        if settings.public_base_url:
            hosts.add((urlsplit(settings.public_base_url).hostname or "").lower())
        return hosts - {""}

    def client_ip(request: Request) -> str:
        if settings.client_ip_header and (ip := request.headers.get(settings.client_ip_header)):
            return ip.strip()
        return request.client.host if request.client else "unknown"

    def not_found() -> FileResponse:
        return FileResponse(STATIC / "not_found.html", status_code=404)

    def is_api(request: Request) -> bool:
        return request.url.path.startswith(("/api/", "/health"))

    def complain(e: Exception) -> None:
        """Once a second at most: during an outage, a line per request would be extra load."""
        nonlocal last_complaint
        if time.monotonic() - last_complaint >= 1:
            last_complaint = time.monotonic()
            log.warning("cache unavailable, using the database: %s: %s", type(e).__name__, e)

    async def try_cache(call, *args) -> bool:
        """The cache only makes things faster: when it's down, carry on without it."""
        try:
            await call(*args)
            return True
        except Exception as e:
            complain(e)
            return False

    async def bury_later(code: str) -> None:
        """Redis was down during a delete and may still hold the link: keep trying until
        that entry would have expired by itself."""
        deadline, delay = time.monotonic() + settings.cache_ttl, 1.0
        while time.monotonic() < deadline:
            await asyncio.sleep(delay)
            if await try_cache(store.bury, code, settings.negative_ttl):
                return
            delay = min(delay * 2, 30.0)

    def cache_seconds(link: Link) -> int:
        return max(1, int(min(settings.cache_ttl, db.seconds_left(link))))

    async def find(code: str) -> Link | None:
        """A popular link that just left the cache costs one query, not one per visitor."""
        task = lookups.get(code)
        if task is None:
            task = lookups[code] = asyncio.create_task(db.get_link(code))
            task.add_done_callback(lambda _: lookups.pop(code, None))
        # Shielded: one visitor closing the page must not cancel it for the others.
        return await asyncio.shield(task)

    # ---------- Errors ----------

    @app.exception_handler(DatabaseUnavailable)
    async def database_down(request: Request, exc: DatabaseUnavailable) -> Response:
        log.error("database unavailable: %s", exc)
        headers = {"Retry-After": "10"}
        if is_api(request):
            message = "The database isn't answering right now. Try again in a moment."
            return error(503, message, headers=headers)
        return FileResponse(STATIC / "unavailable.html", status_code=503, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echoes the input: it can hold values JSON can't express, like NaN.
        first = exc.errors()[0]
        field = next((f for f in ("url", "alias") if f in first["loc"]), None)
        if first["type"] == "string_too_long":
            message = f"That {'link' if field == 'url' else 'alias'} is too long."
        elif field:
            message = f"Send {field} as text."
        else:
            message = 'Send JSON like {"url": "https://example.com"}.'
        return error(422, message, field)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:
        if exc.status_code == 404 and not is_api(request):
            return not_found()
        return error(exc.status_code, str(exc.detail), headers=exc.headers)

    # ---------- Pages and health ----------

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/s/{code}", include_in_schema=False)
    async def stats_page(code: str) -> FileResponse:
        return FileResponse(STATIC / "stats.html")

    @app.get("/health/live")
    async def live() -> dict:
        """Is the process running? For restarts: an outage elsewhere isn't a reason for one."""
        return {"status": "ok"}

    @app.get("/health")
    async def health() -> JSONResponse:
        """Can it serve? Without the cache it's slower, without the database it isn't ready."""
        db_ok, cache_ok = await asyncio.gather(db.ping(), store.ping())
        return JSONResponse(
            {"status": "ok" if db_ok and cache_ok else "degraded", "database": db_ok, "cache": cache_ok},
            status_code=200 if db_ok else 503,
        )

    # ---------- API ----------

    @app.post("/api/links", status_code=201)
    async def create_link(body: CreateLink, request: Request) -> JSONResponse:
        try:
            url = normalize_url(body.url, own_hosts(request))
        except InvalidURL as e:
            return error(422, str(e), "url")
        alias = None
        if body.alias:
            try:
                alias = validate_alias(body.alias.strip())
            except InvalidURL as e:
                return error(422, str(e), "alias")
        verdict = await limiter.check(client_ip(request), clock())
        if not verdict.allowed:
            wait = max(1, round(verdict.retry_after))
            message = f"You're making links quickly. Try again in {wait}s."
            if verdict.everyone:
                message = "This demo has made all its links for today. Try again tomorrow."
            return error(429, message, headers={"Retry-After": str(wait)})

        token = secrets.token_urlsafe(24)
        try:
            link = await db.create_link(url, token, codes, alias)
        except AliasTaken:
            return error(409, "That alias is taken. Try another.", "alias")
        # Someone may have visited /<alias> before it existed, leaving a "doesn't
        # exist" entry in the cache. Replace it, so the new link works now.
        await try_cache(store.put, link.code, Resolved(link.id, link.url), cache_seconds(link))
        root = base_url(request)
        return JSONResponse(
            {
                "code": link.code,
                "url": link.url,
                "short_url": f"{root}/{link.code}",
                "stats_url": f"{root}/s/{link.code}",
                "manage_token": token,
                "created_at": link.created_at.isoformat(),
            },
            status_code=201,
        )

    @app.get("/api/links/{code}/stats")
    async def link_stats(code: str, request: Request) -> JSONResponse:
        if settings.drain_on_read:
            await aggregator.drain()
        stats = await db.link_stats(code) if CODE.fullmatch(code) else None
        if stats is None:
            return error(404, "No link with that code.")
        stats["short_url"] = f"{base_url(request)}/{code}"
        return JSONResponse(stats)

    @app.delete("/api/links/{code}", status_code=204)
    async def delete_link(code: str, request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return error(401, "Missing manage token.")
        token = auth[7:].strip()
        admin = bool(settings.admin_token) and hmac.compare_digest(
            token.encode(), settings.admin_token.encode()
        )
        try:
            deleted = bool(CODE.fullmatch(code)) and await db.delete_link(code, token, admin)
        except NotOwner:
            return error(403, "That token can't delete this link.")
        if not deleted:
            return error(404, "No link with that code.")
        if not await try_cache(store.bury, code, settings.negative_ttl):
            task = asyncio.create_task(bury_later(code))
            background.add(task)
            task.add_done_callback(background.discard)
        return Response(status_code=204)

    @app.get("/api/system")
    async def system() -> Response:
        if settings.drain_on_read:
            await aggregator.drain()
        try:
            m = await store.metrics()
        except Exception:
            return error(503, "The cache isn't answering, so there are no live numbers.")
        hits, misses, negative = m.get("cache_hit", 0), m.get("cache_miss", 0), m.get("negative_hit", 0)
        total = hits + misses + negative
        seen = m.get("worker_seen")
        return JSONResponse(
            {
                "instance": INSTANCE,
                "cache": store.name,
                "database": db.name,
                "lookups": int(total),
                "cache_hit_rate": (hits + negative) / total if total else None,
                "queue_backlog": int(m["backlog"]),
                "events_processed": int(m.get("processed", 0)),
                "uncounted_clicks": uncounted,
                "worker_last_seen": round(max(0.0, time.time() - seen), 1) if seen else None,
                "link_days": settings.link_days or None,
            }
        )

    # HEAD too: link checkers and unfurl bots use it. They're counted like any
    # click and show up under the "bot" device class.
    @app.api_route("/{code}", methods=["GET", "HEAD"], include_in_schema=False)
    async def follow(code: str, request: Request) -> Response:
        """The hot path. Cache hit: one Redis round trip, no database."""
        nonlocal uncounted
        started = time.perf_counter()
        if not CODE.fullmatch(code):
            return not_found()
        now = clock()
        ref = referrer_host(request.headers.get("referer", ""))
        device = classify_device(request.headers.get("user-agent", ""))

        status = "HIT"
        try:
            result = await store.resolve(code, now, ref, device)
        except Exception as e:
            # Cache down: keep redirecting from the database, without counting.
            complain(e)
            result, status = None, "BYPASS"

        if result is NOT_FOUND:
            return not_found()
        if result is None:
            link = await find(code)
            if link is None:
                if status != "BYPASS":
                    await try_cache(store.remember_missing, code, settings.negative_ttl)
                return not_found()
            result = Resolved(link.id, link.url)
            if status != "BYPASS":
                status = "MISS"
                counted = await try_cache(store.remember, code, result, cache_seconds(link), now, ref, device)
            else:
                counted = False
            uncounted += not counted

        elapsed = (time.perf_counter() - started) * 1000
        return RedirectResponse(
            result.url,
            status_code=302,
            headers={
                # 302 + no-store means every click reaches us and gets counted.
                # A 301 would be cached by browsers and clicks would vanish.
                "Cache-Control": "private, no-store",
                "X-Cache": status,
                "Server-Timing": f'resolve;desc="{status}";dur={elapsed:.2f}',
            },
        )

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = create_app()
