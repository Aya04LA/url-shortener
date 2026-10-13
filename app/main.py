import asyncio
import contextlib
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
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .codes import CodeGenerator
from .config import Settings, database_settings
from .db import AliasTaken, Database, NotOwner
from .ratelimit import NoLimit, RateLimitClient
from .store import NOT_FOUND, MemoryStore, RedisStore, Resolved
from .urls import InvalidURL, classify_device, normalize_url, referrer_host, validate_alias
from .worker import Aggregator

log = logging.getLogger("shortener")

STATIC = Path(__file__).parent / "static"
INSTANCE = socket.gethostname()
CODE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class CreateLink(BaseModel):
    url: str = Field(max_length=4096)
    alias: str | None = Field(default=None, max_length=64)


def error(status: int, message: str, field: str | None = None, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": message, "field": field}, status_code=status, headers=headers)


def make_db(settings: Settings) -> Database:
    return Database(*database_settings(settings.database_url))


def make_store(settings: Settings):
    return RedisStore.from_url(settings.redis_url) if settings.redis_url else MemoryStore()


def make_limiter(settings: Settings):
    if not settings.rate_limiter_url:
        return NoLimit()
    return RateLimitClient(settings.rate_limiter_url, settings.create_limit, settings.create_window)


def build_services(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    return settings, make_db(settings), make_store(settings), make_limiter(settings)


def create_app(
    settings: Settings | None = None,
    db: Database | None = None,
    store=None,
    limiter=None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """Services default to what the environment configures; tests pass their own."""
    settings = settings or Settings.from_env()
    db = db if db is not None else make_db(settings)
    store = store if store is not None else make_store(settings)
    limiter = limiter if limiter is not None else make_limiter(settings)
    codes = CodeGenerator(settings.secret_key.encode())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.create_schema()
        await store.setup()
        stop = asyncio.Event()
        worker = None
        if settings.run_worker:
            worker = asyncio.create_task(Aggregator(store, db).run_forever(stop))
        log.info("db=%s cache=%s worker=%s", db.name, store.name, bool(worker))
        yield
        stop.set()
        if worker:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
        await limiter.close()
        await store.close()
        await db.close()

    app = FastAPI(
        title="Snip",
        description="A URL shortener with a one-round-trip redirect path and asynchronous click analytics.",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def served_by(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Served-By"] = INSTANCE
        return response

    def base_url(request: Request) -> str:
        return settings.public_base_url or str(request.base_url).rstrip("/")

    def own_hosts(request: Request) -> set[str]:
        hosts = {(request.url.hostname or "").lower()}
        if settings.public_base_url:
            hosts.add((urlsplit(settings.public_base_url).hostname or "").lower())
        return hosts - {""}

    def not_found() -> FileResponse:
        return FileResponse(STATIC / "not_found.html", status_code=404)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/s/{code}", include_in_schema=False)
    async def stats_page(code: str) -> FileResponse:
        return FileResponse(STATIC / "stats.html")

    @app.get("/health")
    async def health() -> JSONResponse:
        db_ok, cache_ok = await db.ping(), await store.ping()
        return JSONResponse(
            {"status": "ok" if db_ok and cache_ok else "degraded", "database": db_ok, "cache": cache_ok},
            status_code=200 if db_ok and cache_ok else 503,
        )

    @app.post("/api/links", status_code=201)
    async def create_link(body: CreateLink, request: Request) -> JSONResponse:
        ip = request.client.host if request.client else "unknown"
        verdict = await limiter.check(f"shorten:{ip}")
        if not verdict.allowed:
            wait = max(1, round(verdict.retry_after))
            return error(
                429, f"You're making links quickly. Try again in {wait}s.", headers={"Retry-After": str(wait)}
            )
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

        token = secrets.token_urlsafe(24)
        try:
            link = await db.create_link(url, token, codes, alias)
        except AliasTaken:
            return error(409, "That alias is taken. Try another.", "alias")
        # Someone may have visited /<alias> before it existed, leaving a
        # "doesn't exist" entry in the cache. Clear it so the new link works now.
        await store.forget(link.code)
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
        stats = await db.link_stats(code, clock())
        if stats is None:
            return error(404, "No link with that code.")
        stats["short_url"] = f"{base_url(request)}/{code}"
        return JSONResponse(stats)

    @app.delete("/api/links/{code}", status_code=204)
    async def delete_link(code: str, request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return error(401, "Missing manage token.")
        try:
            deleted = await db.delete_link(code, auth[7:].strip())
        except NotOwner:
            return error(403, "That token can't delete this link.")
        if not deleted:
            return error(404, "No link with that code.")
        await store.forget(code)
        return Response(status_code=204)

    @app.get("/api/system")
    async def system() -> dict:
        m = await store.metrics()
        hits, misses, negative = m.get("cache_hit", 0), m.get("cache_miss", 0), m.get("negative_hit", 0)
        lookups = hits + misses + negative
        seen = m.get("worker_seen")
        return {
            "instance": INSTANCE,
            "cache": store.name,
            "database": db.name,
            "lookups": int(lookups),
            "cache_hit_rate": (hits + negative) / lookups if lookups else None,
            "queue_backlog": max(0, int(m.get("enqueued", 0) - m.get("processed", 0))),
            "events_processed": int(m.get("processed", 0)),
            "worker_last_seen": round(time.time() - seen, 1) if seen else None,
        }

    # HEAD too: link checkers and unfurl bots use it. They're counted like any
    # click and show up under the "bot" device class.
    @app.api_route("/{code}", methods=["GET", "HEAD"], include_in_schema=False)
    async def follow(code: str, request: Request) -> Response:
        """The hot path. Cache hit: one Redis round trip, no database."""
        started = time.perf_counter()
        if not CODE.match(code):
            return not_found()
        now = clock()
        ref = referrer_host(request.headers.get("referer", ""))
        device = classify_device(request.headers.get("user-agent", ""))

        cache_ok = True
        try:
            result = await store.resolve(code, now, ref, device)
        except Exception:
            # Cache down: keep redirecting from the database, skip analytics.
            log.warning("cache unavailable, falling back to database", exc_info=True)
            result, cache_ok = None, False

        status = "HIT"
        if result is NOT_FOUND:
            return not_found()
        if result is None:
            status = "MISS" if cache_ok else "BYPASS"
            link = await db.get_link(code)
            if link is None:
                if cache_ok:
                    await store.remember_missing(code, settings.negative_ttl)
                return not_found()
            result = Resolved(link.id, link.url)
            if cache_ok:
                await store.remember(code, result, settings.cache_ttl, now, ref, device)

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
