import logging
import os
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

log = logging.getLogger("shortener")

DEV_SECRET = "dev-only-secret-change-me"


def _bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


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
    connect_args = {"ssl": "require"} if sslmode and sslmode != "disable" else {}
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
    run_worker: bool = True
    cache_ttl: int = 86_400
    negative_ttl: int = 60

    @classmethod
    def from_env(cls) -> "Settings":
        settings = cls(
            database_url=os.environ.get("DATABASE_URL") or cls.database_url,
            redis_url=os.environ.get("REDIS_URL") or os.environ.get("KV_URL") or None,
            secret_key=os.environ.get("SECRET_KEY") or DEV_SECRET,
            public_base_url=(os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/") or None,
            rate_limiter_url=(os.environ.get("RATE_LIMITER_URL") or "").rstrip("/") or None,
            create_limit=int(os.environ.get("CREATE_LIMIT", "20")),
            create_window=float(os.environ.get("CREATE_WINDOW", "60")),
            run_worker=_bool(os.environ.get("RUN_WORKER", "true")),
            cache_ttl=int(os.environ.get("CACHE_TTL", "86400")),
        )
        if settings.secret_key == DEV_SECRET:
            log.warning("SECRET_KEY is not set; short codes use a public development key")
        return settings
