"""Postgres (or SQLite locally) is the source of truth for links and click aggregates."""

import hashlib
import hmac
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import BigInteger, DateTime, Integer, String, Text, delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .codes import CodeGenerator

# SQLite only auto-increments a column declared exactly INTEGER PRIMARY KEY.
BigId = BigInteger().with_variant(Integer, "sqlite")


class Base(DeclarativeBase):
    pass


class Link(Base):
    __tablename__ = "links"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    # Nullable only for the instant between INSERT (which assigns the id) and
    # setting the code derived from that id, inside one transaction.
    code: Mapped[str | None] = mapped_column(String(32), unique=True)
    url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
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


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Database:
    def __init__(self, url: str, connect_args: dict | None = None) -> None:
        self.engine: AsyncEngine = create_async_engine(
            url, connect_args=connect_args or {}, pool_pre_ping=not url.startswith("sqlite")
        )
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)
        self._insert = pg_insert if self.engine.dialect.name == "postgresql" else sqlite_insert

    @property
    def name(self) -> str:
        return self.engine.dialect.name

    async def create_schema(self) -> None:
        # A real deployment would run Alembic migrations; for this project the
        # schema is small and additive, so create_all on startup is enough.
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def close(self) -> None:
        await self.engine.dispose()

    async def ping(self) -> bool:
        try:
            async with self.session() as s:
                await s.execute(select(1))
            return True
        except Exception:
            return False

    async def create_link(
        self, url: str, owner_token: str, codes: CodeGenerator, alias: str | None = None
    ) -> Link:
        async with self.session() as s:
            # Check before adding the row, or autoflush would insert it first.
            if alias and await s.scalar(select(Link.id).where(Link.code == alias)):
                raise AliasTaken(alias)
            link = Link(url=url, owner_token_hash=hash_token(owner_token), code=alias)
            s.add(link)
            if alias:
                try:
                    await s.commit()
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
            await s.commit()
            return link

    async def get_link(self, code: str) -> Link | None:
        async with self.session() as s:
            return await s.scalar(select(Link).where(Link.code == code))

    async def delete_link(self, code: str, owner_token: str) -> bool:
        """False if there's no such link. Raises NotOwner if the token is wrong."""
        async with self.session.begin() as s:
            link = await s.scalar(select(Link).where(Link.code == code))
            if link is None:
                return False
            if not hmac.compare_digest(link.owner_token_hash, hash_token(owner_token)):
                raise NotOwner(code)
            await s.execute(delete(ClickMinute).where(ClickMinute.link_id == link.id))
            await s.execute(delete(ClickDim).where(ClickDim.link_id == link.id))
            await s.delete(link)
            return True

    async def apply_clicks(self, events: list[ClickEvent]) -> int:
        """Fold a batch of click events into the aggregate tables in one transaction.

        Events are pre-aggregated in Python, so a batch of 500 clicks on one link
        in one minute becomes a single upsert row instead of 500 writes.
        Returns how many events were applied (clicks on deleted links are dropped).
        """
        async with self.session.begin() as s:
            ids = {e.link_id for e in events}
            live = set((await s.scalars(select(Link.id).where(Link.id.in_(ids)))).all())
            events = [e for e in events if e.link_id in live]
            if not events:
                return 0

            totals = Counter(e.link_id for e in events)
            minutes = Counter((e.link_id, int(e.ts // 60)) for e in events)
            dims = Counter((e.link_id, "referrer", e.referrer[:255]) for e in events)
            dims.update((e.link_id, "device", e.device) for e in events)

            stmt = self._insert(ClickMinute).values(
                [{"link_id": l, "minute": m, "count": c} for (l, m), c in minutes.items()]
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["link_id", "minute"],
                    set_={"count": ClickMinute.count + stmt.excluded.count},
                )
            )
            stmt = self._insert(ClickDim).values(
                [{"link_id": l, "dim": d, "value": v, "count": c} for (l, d, v), c in dims.items()]
            )
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=["link_id", "dim", "value"],
                    set_={"count": ClickDim.count + stmt.excluded.count},
                )
            )
            for link_id, n in totals.items():
                await s.execute(
                    update(Link).where(Link.id == link_id).values(click_count=Link.click_count + n)
                )
            return len(events)

    async def link_stats(self, code: str, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        async with self.session() as s:
            link = await s.scalar(select(Link).where(Link.code == code))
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
                age = current - minute  # 0 = this minute
                if age < 60:
                    last_60m[59 - age] += count
                last_24h[23 - age // 60] += count
            dims = await s.execute(
                select(ClickDim.dim, ClickDim.value, ClickDim.count)
                .where(ClickDim.link_id == link.id)
                .order_by(ClickDim.count.desc())
            )
            breakdown: dict[str, list[dict]] = {"referrer": [], "device": []}
            for dim, value, count in dims:
                if len(breakdown.setdefault(dim, [])) < 8:
                    breakdown[dim].append({"value": value, "count": count})
        return {
            "code": link.code,
            "url": link.url,
            "created_at": link.created_at.isoformat(),
            "total": link.click_count,
            "last_60m": last_60m,
            "last_24h": last_24h,
            "referrers": breakdown["referrer"],
            "devices": breakdown["device"],
        }
