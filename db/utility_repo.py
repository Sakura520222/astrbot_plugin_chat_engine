"""Storage for session settings and durable reminders."""

import asyncio
from collections import OrderedDict
from datetime import datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    String,
    Text,
    delete,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from .models import ChatEngineBase


class SessionOrigin(ChatEngineBase):
    __tablename__ = "ce_session_origins"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_key: Mapped[str] = mapped_column(String(512), index=True)
    umo: Mapped[str] = mapped_column(String(1024))


class SessionPolicy(ChatEngineBase):
    __tablename__ = "ce_session_policies"

    scope: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_key: Mapped[str] = mapped_column(String(512), index=True)
    umo: Mapped[str] = mapped_column(String(1024))
    persona_id: Mapped[int | None] = mapped_column(default=None)
    quiet_start: Mapped[str] = mapped_column(String(5), default="")
    quiet_end: Mapped[str] = mapped_column(String(5), default="")
    reply_instructions: Mapped[str] = mapped_column(Text, default="")
    digest_enabled: Mapped[bool] = mapped_column(Boolean, default=False)


class Reminder(ChatEngineBase):
    __tablename__ = "ce_reminders"

    id: Mapped[str] = mapped_column(String(12), primary_key=True)
    session_key: Mapped[str] = mapped_column(String(512), index=True)
    umo: Mapped[str] = mapped_column(String(1024))
    text: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime] = mapped_column(DateTime)
    scope: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    retry_at: Mapped[datetime | None] = mapped_column(DateTime, default=None)

    __table_args__ = (Index("ix_ce_reminders_status_due", "status", "due_at"),)


class DigestSource(ChatEngineBase):
    __tablename__ = "ce_digest_sources"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(64), index=True)
    message_id: Mapped[str] = mapped_column(String(128))
    text: Mapped[str] = mapped_column(Text)


def _scope(umo: str) -> str:
    # Stable even on databases using a case-insensitive text collation.
    return sha256(umo.encode()).hexdigest()


def in_quiet_hours(start: str, end: str, now: str) -> bool:
    if not start or not end or start == end:
        return False
    return start <= now < end if start < end else now >= start or now < end


class UtilityRepository:
    def __init__(self, factory: async_sessionmaker):
        self._factory = factory
        self._locks = [asyncio.Lock() for _ in range(32)]
        self._known_origins: OrderedDict[tuple[str, str], None] = OrderedDict()

    async def remember_origin(self, key: str, umo: str) -> None:
        """Persist the exact routing identity supplied by a platform event."""
        if not (0 < len(key) <= 512 and 0 < len(umo) <= 1024):
            return
        pair = (key, umo)
        if pair in self._known_origins:
            self._known_origins.move_to_end(pair)
            return

        ident = _scope(f"{len(key)}:{key}{umo}")
        async with self._locks[hash(ident) % len(self._locks)]:
            if pair not in self._known_origins:
                async with self._factory() as db:
                    if await db.get(SessionOrigin, ident) is None:
                        db.add(SessionOrigin(id=ident, session_key=key, umo=umo))
                        await db.commit()
                self._known_origins[pair] = None
                if len(self._known_origins) > 1024:
                    self._known_origins.popitem(last=False)

    async def get_policy(self, umo: str) -> SessionPolicy | None:
        async with self._factory() as db:
            return await db.get(SessionPolicy, _scope(umo))

    async def session_keys(self) -> set[str]:
        async with self._factory() as db:
            query = select(SessionPolicy.session_key).union(
                select(Reminder.session_key), select(SessionOrigin.session_key)
            )
            return set(await db.scalars(query))

    async def origins(self, key: str) -> set[str]:
        query = (
            select(SessionOrigin.session_key, SessionOrigin.umo)
            .where(SessionOrigin.session_key == key)
            .union_all(
                select(SessionPolicy.session_key, SessionPolicy.umo).where(
                    SessionPolicy.session_key == key
                ),
                select(Reminder.session_key, Reminder.umo)
                .where(Reminder.session_key == key)
                .group_by(Reminder.scope, Reminder.session_key, Reminder.umo),
            )
        )
        async with self._factory() as db:
            return {
                umo for stored_key, umo in await db.execute(query) if stored_key == key
            }

    async def set_policy(
        self,
        key: str,
        umo: str,
        *,
        persona_id: int | None,
        quiet_start: str,
        quiet_end: str,
        digest_enabled: bool,
        reply_instructions: str,
    ) -> None:
        scope = _scope(umo)
        async with self._locks[hash(scope) % len(self._locks)], self._factory() as db:
            policy = await db.get(SessionPolicy, scope)
            if policy is None:
                policy = SessionPolicy(scope=scope, session_key=key, umo=umo)
                db.add(policy)
            if key == umo:
                policy.session_key = key
            policy.persona_id = persona_id
            policy.quiet_start = quiet_start
            policy.quiet_end = quiet_end
            policy.reply_instructions = reply_instructions
            policy.digest_enabled = digest_enabled
            if not digest_enabled:
                await db.execute(
                    delete(DigestSource).where(DigestSource.scope == scope)
                )
            await db.commit()

    async def record_digest(self, umo: str, message_id: str, text: str) -> None:
        scope = _scope(umo)
        async with self._locks[hash(scope) % len(self._locks)], self._factory() as db:
            policy = await db.get(SessionPolicy, scope)
            if not policy or not policy.digest_enabled:
                return
            exists = await db.scalar(
                select(DigestSource.id)
                .where(
                    DigestSource.scope == scope, DigestSource.message_id == message_id
                )
                .limit(1)
            )
            if exists is not None:
                return
            db.add(DigestSource(scope=scope, message_id=message_id, text=text))
            await db.flush()
            oldest = await db.scalar(
                select(DigestSource.id)
                .where(DigestSource.scope == scope)
                .order_by(DigestSource.id.desc())
                .offset(59)
                .limit(1)
            )
            if oldest is not None:
                await db.execute(
                    delete(DigestSource).where(
                        DigestSource.scope == scope, DigestSource.id < oldest
                    )
                )
            await db.commit()

    async def digest_sources(self, umo: str, limit: int) -> list[dict]:
        scope = _scope(umo)
        async with self._factory() as db:
            rows = list(
                await db.scalars(
                    select(DigestSource)
                    .where(DigestSource.scope == scope)
                    .order_by(DigestSource.id.desc())
                    .limit(limit)
                )
            )
        return [{"id": row.message_id, "text": row.text} for row in reversed(rows)]

    async def clear_digest(self, key: str, *, umo: str | None = None) -> None:
        async with self._factory() as db:
            scopes = select(SessionPolicy.scope).where(SessionPolicy.session_key == key)
            if umo:
                scopes = (
                    select(SessionPolicy.scope).where(
                        SessionPolicy.scope == _scope(umo)
                    )
                    if key == umo
                    else scopes.where(SessionPolicy.scope == _scope(umo))
                )
            await db.execute(delete(DigestSource).where(DigestSource.scope.in_(scopes)))
            await db.commit()

    async def create_reminder(
        self, key: str, umo: str, text: str, due_at: datetime
    ) -> str | None:
        ident = uuid4().hex[:12]
        scope = _scope(umo)
        async with self._locks[hash(scope) % len(self._locks)], self._factory() as db:
            pending = await db.scalar(
                select(func.count())
                .select_from(Reminder)
                .where(Reminder.scope == scope, Reminder.status == "pending")
            )
            if pending >= 20:
                return None
            db.add(
                Reminder(
                    id=ident,
                    session_key=key,
                    umo=umo,
                    scope=scope,
                    text=text,
                    due_at=due_at,
                )
            )
            await db.commit()
        return ident

    async def list_reminders(self, key: str, *, umo: str) -> list[Reminder]:
        query = select(Reminder).where(
            Reminder.scope == _scope(umo),
            True if key == umo else Reminder.session_key == key,
        )
        query = query.order_by(
            (Reminder.status == "pending").desc(), Reminder.due_at.desc(), Reminder.id
        ).limit(100)
        async with self._factory() as db:
            return list(await db.scalars(query))

    async def due(self, now: datetime) -> list[Reminder]:
        query = (
            select(Reminder)
            .where(
                Reminder.status == "pending",
                Reminder.due_at <= now,
                or_(Reminder.retry_at.is_(None), Reminder.retry_at <= now),
            )
            .order_by(Reminder.due_at, Reminder.id)
            .limit(30)
        )
        async with self._factory() as db:
            return list(await db.scalars(query))

    async def transition(
        self,
        key: str,
        ident: str,
        before: str,
        after: str,
        *,
        umo: str | None = None,
        retry_at: datetime | None = None,
    ) -> bool:
        query = update(Reminder).where(
            True if key == umo else Reminder.session_key == key,
            Reminder.id == ident,
            Reminder.status == before,
        )
        if umo is not None:
            query = query.where(Reminder.scope == _scope(umo))
        async with self._factory() as db:
            result = await db.execute(query.values(status=after, retry_at=retry_at))
            await db.commit()
            return result.rowcount == 1

    async def prune_reminders(self, before: datetime) -> None:
        async with self._factory() as db:
            await db.execute(
                delete(Reminder).where(
                    Reminder.due_at < before, Reminder.status != "pending"
                )
            )
            await db.commit()
