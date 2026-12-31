import hashlib
import logging
import os
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

log = logging.getLogger("shortener")

DEV_SECRET = "dev-only-secret-change-me"


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    if value:
        raise ValueError(f"{name} must be true or false, not {value!r}")
    return default


def _number(name: str, default: float, minimum: float = 0) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = float("nan")
    if not minimum <= value < 1e12:
        raise ValueError(f"{name} must be a number, at least {minimum:g}, not {raw!r}")
    return value


def database_settings(url: str) -> tuple[str, dict]:
    """Turn a provider URL (Neon, Render, Supabase...) into an asyncpg URL + connect args.

    Providers hand out `postgres://...?sslmode=require`. SQLAlchemy needs the
    `postgresql+asyncpg` driver name, and asyncpg doesn't understand libpq's
    sslmode/channel_binding parameters, so SSL moves into connect_args.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql"):
        return url, {}
    query = dict(parse_qsl(parts.query))
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    connect_args: dict = {"ssl": "require"} if sslmode and sslmode != "disable" else {}
    if "pooler" in (parts.hostname or ""):
        # Behind a transaction pooler (PgBouncer) the next statement can run on another
        # connection, where a prepared statement from this one doesn't exist.
        connect_args["statement_cache_size"] = 0
        query["prepared_statement_cache_size"] = "0"
    return urlunsplit(parts._replace(scheme="postgresql+asyncpg", query=urlencode(query))), connect_args


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite+aiosqlite:///./shortener.db"
    redis_url: str | None = None
    secret_key: str = DEV_SECRET
    public_base_url: str | None = None
    rate_limiter_url: str | None = None
    create_limit: int = 20
    create_window: float = 60.0
    create_per_day: int = 0  # by everyone together; 0 = no limit
    link_days: int = 0  # links expire after this many days; 0 = never
    admin_token: str | None = None
    client_ip_header: str | None = None
    run_worker: bool = True
    drain_on_read: bool = False
    cache_ttl: int = 3600
    negative_ttl: int = 60

    @classmethod
    def from_env(cls) -> "Settings":
        database_url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or cls.database_url
        secret_key = os.environ.get("SECRET_KEY")
        if not secret_key and database_url.startswith("postgres"):
            # The database address holds a password, so it's secret and stable too.
            secret_key = hashlib.sha256(f"snip:{database_url}".encode()).hexdigest()
        settings = cls(
            database_url=database_url,
            redis_url=os.environ.get("REDIS_URL") or os.environ.get("KV_URL") or None,
            secret_key=secret_key or DEV_SECRET,
            public_base_url=(os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/") or None,
            rate_limiter_url=(os.environ.get("RATE_LIMITER_URL") or "").rstrip("/") or None,
            create_limit=int(_number("CREATE_LIMIT", cls.create_limit)),
            create_window=_number("CREATE_WINDOW", cls.create_window, minimum=1),
            create_per_day=int(_number("CREATE_PER_DAY", cls.create_per_day)),
            link_days=int(_number("LINK_DAYS", cls.link_days)),
            admin_token=os.environ.get("ADMIN_TOKEN") or None,
            client_ip_header=os.environ.get("CLIENT_IP_HEADER") or None,
            run_worker=_bool("RUN_WORKER", cls.run_worker),
            drain_on_read=_bool("DRAIN_ON_READ", cls.drain_on_read),
            cache_ttl=int(_number("CACHE_TTL", cls.cache_ttl, minimum=1)),
        )
        if settings.secret_key == DEV_SECRET:
            log.warning("SECRET_KEY is not set; short codes use a public development key")
        return settings
