"""Postgres (or SQLite locally) is the source of truth for links and click aggregates."""

import asyncio
import hashlib
import hmac
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import asyncpg
from sqlalchemy import BigInteger, DateTime, Integer, String, Text, case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DataError, IntegrityError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .codes import CodeGenerator

# SQLite only auto-increments a column declared exactly INTEGER PRIMARY KEY.
BigId = BigInteger().with_variant(Integer, "sqlite")


KEEP_MINUTES = 2 * 24 * 60  # the charts show 24 hours; older minute rows are removed
SCHEMA_LOCK = 0x534E4950  # any fixed number ("SNIP")


class Base(DeclarativeBase):
    pass


class Link(Base):
    __tablename__ = "links"
    # Without it SQLite reuses the id of the newest deleted link, and so its code.
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    # Nullable only for the instant between INSERT (which assigns the id) and
    # setting the code derived from that id, inside one transaction.
    code: Mapped[str | None] = mapped_column(String(32), unique=True)
    url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # Only a hash is stored: a database leak doesn't let anyone delete links.
    owner_token_hash: Mapped[str] = mapped_column(String(64))
    click_count: Mapped[int] = mapped_column(BigInteger, default=0)


class ClickMinute(Base):
    """Clicks per link per minute. One row per active minute, not per click."""

    __tablename__ = "click_minutes"

    link_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    minute: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # unix time // 60
    count: Mapped[int] = mapped_column(BigInteger, default=0)


class ClickDim(Base):
    """Running totals per link for one dimension: referrer host or device class."""

    __tablename__ = "click_dims"

    link_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    dim: Mapped[str] = mapped_column(String(16), primary_key=True)
    value: Mapped[str] = mapped_column(String(255), primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger, default=0)


@dataclass(frozen=True)
class ClickEvent:
    link_id: int
    ts: float
    referrer: str
    device: str


class AliasTaken(Exception):
    pass


class NotOwner(Exception):
    pass


class DatabaseUnavailable(Exception):
    """Can't be reached, or doesn't answer in time. Worth trying again."""


class BadEvent(Exception):
    """The database refuses a value in this batch. Trying again won't help."""


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=UTC)  # SQLite forgets the time zone


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Database:
    def __init__(
        self,
        url: str,
        connect_args: dict | None = None,
        link_days: int = 0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        options: dict = {"connect_args": connect_args or {}}
        if not url.startswith("sqlite"):
            # A database that hangs must not make every visitor wait with it.
            options["connect_args"] = {"timeout": 5, "command_timeout": 5} | options["connect_args"]
            options |= {"pool_pre_ping": True, "pool_timeout": 5, "pool_recycle": 300}
        self.engine: AsyncEngine = create_async_engine(url, **options)
        self.link_days = link_days
        self._clock = clock
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self._insert = pg_insert if self.engine.dialect.name == "postgresql" else sqlite_insert

    @property
    def name(self) -> str:
        return self.engine.dialect.name

    async def create_schema(self) -> None:
        # A real deployment would run Alembic migrations; for this project the
        # schema is small and additive, so create_all on startup is enough.
        async with self._schema_lock:
            if self._schema_ready:
                return
            async with self.engine.begin() as conn:
                if self.name == "postgresql":
                    # Instances start together. "Create it if it doesn't exist" isn't
                    # atomic in Postgres, so they take turns.
                    await conn.execute(select(func.pg_advisory_xact_lock(SCHEMA_LOCK)))
                await conn.run_sync(Base.metadata.create_all)
            self._schema_ready = True

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        """One transaction. The tables are created on first use, so the app can start
        before its database does."""
        try:
            if not self._schema_ready:
                await self.create_schema()
            async with self.session.begin() as s:
                yield s
        except (
            OperationalError,
            InterfaceError,
            PoolTimeout,
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
        ) as e:  # OSError includes TimeoutError and "connection refused"
            raise DatabaseUnavailable(f"{type(e).__name__}: {e}") from e

    def _expired_before(self) -> datetime | None:
        if not self.link_days:
            return None
        return datetime.fromtimestamp(self._clock(), UTC) - timedelta(days=self.link_days)

    def _find(self, code: str):
        query = select(Link).where(Link.code == code)
        limit = self._expired_before()
        return query if limit is None else query.where(Link.created_at > limit)

    def seconds_left(self, link: Link) -> float:
        """Until the link expires."""
        if not self.link_days:
            return float("inf")
        return _utc(link.created_at).timestamp() + self.link_days * 86_400 - self._clock()

    @staticmethod
    async def _remove(s: AsyncSession, ids: list[int]) -> None:
        for table, column in (
            (ClickMinute, ClickMinute.link_id),
            (ClickDim, ClickDim.link_id),
            (Link, Link.id),
        ):
            await s.execute(delete(table).where(column.in_(ids)))

    async def close(self) -> None:
        await self.engine.dispose()

    async def ping(self) -> bool:
        try:
            async with self._transaction() as s:
                await s.execute(select(1))
            return True
        except Exception:
            return False

    async def create_link(
        self, url: str, owner_token: str, codes: CodeGenerator, alias: str | None = None
    ) -> Link:
        async with self._transaction() as s:
            # Check before adding the row, or autoflush would insert it first.
            if alias and (taken := await s.scalar(select(Link).where(Link.code == alias))):
                if self.seconds_left(taken) > 0:
                    raise AliasTaken(alias)
                await self._remove(s, [taken.id])
                s.expunge(taken)
            link = Link(
                url=url,
                owner_token_hash=hash_token(owner_token),
                code=alias,
                created_at=datetime.fromtimestamp(self._clock(), UTC),
                click_count=0,
            )
            s.add(link)
            if alias:
                try:
                    await s.flush()
                except IntegrityError:  # lost a race for the same alias
                    raise AliasTaken(alias) from None
                return link
            await s.flush()  # assigns link.id
            for attempt in (0, 1):
                code = codes.encode(link.id, attempt)
                # A generated code only collides if someone chose that exact
                # 7-character string as an alias. Attempt 1 draws from a range
                # no other id ever uses.
                if not await s.scalar(select(Link.id).where(Link.code == code)):
                    link.code = code
                    break
            else:
                raise RuntimeError(f"no free code for link {link.id}")
            return link

    async def get_link(self, code: str) -> Link | None:
        async with self._transaction() as s:
            return await s.scalar(self._find(code))

    async def delete_link(self, code: str, owner_token: str, admin: bool = False) -> bool:
        """False if there's no such link. Raises NotOwner if the token is wrong."""
        async with self._transaction() as s:
            # Locked, so a batch of clicks can't add rows for a link that's going away.
            link = await s.scalar(select(Link).where(Link.code == code).with_for_update())
            if link is None:
                return False
            if not admin and not hmac.compare_digest(link.owner_token_hash, hash_token(owner_token)):
                raise NotOwner(code)
            await self._remove(s, [link.id])
            return True

    async def prune(self) -> None:
        """Remove expired links and minute rows no chart shows any more."""
        async with self._transaction() as s:
            oldest = int(self._clock() // 60) - KEEP_MINUTES
            await s.execute(delete(ClickMinute).where(ClickMinute.minute < oldest))
            limit = self._expired_before()
            if limit is not None:
                expired = select(Link.id).where(Link.created_at <= limit).order_by(Link.id).limit(1000)
                ids = (await s.scalars(expired.with_for_update())).all()
                if ids:
                    await self._remove(s, list(ids))

    async def apply_clicks(self, events: list[ClickEvent]) -> int:
        """Fold a batch of click events into the aggregate tables in one transaction.

        Events are pre-aggregated in Python, so a batch of 500 clicks on one link
        in one minute becomes a single upsert row instead of 500 writes.
        Returns how many events were applied (clicks on deleted links are dropped).
        """
        try:
            async with self._transaction() as s:
                return await self._apply(s, events)
        except (DataError, IntegrityError) as e:
            raise BadEvent(str(e.orig)) from e

    async def _apply(self, s: AsyncSession, events: list[ClickEvent]) -> int:
        if events:
            ids = {e.link_id for e in events}
            # Locked in id order, so two workers with the same links can't block each other.
            rows = select(Link.id).where(Link.id.in_(ids)).order_by(Link.id).with_for_update()
            live = set((await s.scalars(rows)).all())
            events = [e for e in events if e.link_id in live]
            if not events:
                return 0

            totals = Counter(e.link_id for e in events)
            minutes = Counter((e.link_id, int(e.ts // 60)) for e in events)
            dims = Counter((e.link_id, "referrer", e.referrer[:255]) for e in events)
            dims.update((e.link_id, "device", e.device) for e in events)

            stmt = self._insert(ClickMinute).values(
                [{"link_id": i, "minute": m, "count": c} for (i, m), c in minutes.items()]
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["link_id", "minute"],
                    set_={"count": ClickMinute.count + stmt.excluded.count},
                )
            )
            stmt = self._insert(ClickDim).values(
                [{"link_id": i, "dim": d, "value": v, "count": c} for (i, d, v), c in dims.items()]
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["link_id", "dim", "value"],
                    set_={"count": ClickDim.count + stmt.excluded.count},
                )
            )
            # One statement for all links: a round trip per link would be most of the work.
            added = case(dict(totals), value=Link.id, else_=0)
            await s.execute(
                update(Link)
                .where(Link.id.in_(totals))
                .values(click_count=Link.click_count + added)
                .execution_options(synchronize_session=False)
            )
        return len(events)

    async def link_stats(self, code: str) -> dict | None:
        now = self._clock()
        async with self._transaction() as s:
            link = await s.scalar(self._find(code))
            if link is None:
                return None
            current = int(now // 60)
            rows = await s.execute(
                select(ClickMinute.minute, ClickMinute.count).where(
                    ClickMinute.link_id == link.id, ClickMinute.minute > current - 24 * 60
                )
            )
            last_60m = [0] * 60
            last_24h = [0] * 24
            for minute, count in rows:
                # 0 = this minute. Another server's clock can be slightly ahead of ours.
                age = max(0, current - minute)
                if age < 60:
                    last_60m[59 - age] += count
                last_24h[23 - age // 60] += count
            breakdown: dict[str, list[dict]] = {}
            for dim in ("referrer", "device"):
                top = await s.execute(
                    select(ClickDim.value, ClickDim.count)
                    .where(ClickDim.link_id == link.id, ClickDim.dim == dim)
                    .order_by(ClickDim.count.desc(), ClickDim.value)
                    .limit(8)
                )
                breakdown[dim] = [{"value": value, "count": count} for value, count in top]
        return {
            "code": link.code,
            "url": link.url,
            "created_at": _utc(link.created_at).isoformat(),
            "total": link.click_count,
            "last_60m": last_60m,
            "last_24h": last_24h,
            "referrers": breakdown["referrer"],
            "devices": breakdown["device"],
        }
