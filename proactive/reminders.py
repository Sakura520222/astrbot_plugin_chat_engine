"""Deliver durable reminders without invoking the chat model."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from astrbot.api import logger

from ..db.utility_repo import UtilityRepository

REMINDER_STATUS = {
    "pending": "待发送",
    "sending": "发送未确认",
    "sent": "已交给平台",
    "failed": "未找到发送平台",
    "unknown": "发送未确认",
    "expired": "已过期",
    "cancelled": "已取消",
}


class ReminderManager:
    def __init__(
        self, repo: UtilityRepository, send: Callable[[str, str], Awaitable[bool]]
    ):
        self.repo = repo
        self.send = send
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="chat-engine-reminders")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def deliver_due(self, now: datetime) -> None:
        for row in await self.repo.due(now):
            if now - row.due_at > timedelta(hours=1):
                await self.repo.transition(
                    row.session_key, row.id, "pending", "expired"
                )
                continue
            # Commit the claim before sending. Never repeat an ambiguous delivery
            # after a restart: a claimed row still shows as unconfirmed.
            if not await self.repo.transition(
                row.session_key, row.id, "pending", "sending"
            ):
                continue
            try:
                sent = await asyncio.wait_for(
                    self.send(row.umo, f"提醒：{row.text}"), timeout=30
                )
                if not sent and now - row.due_at < timedelta(minutes=5):
                    # False means there was no matching adapter; no delivery was attempted.
                    await self.repo.transition(
                        row.session_key,
                        row.id,
                        "sending",
                        "pending",
                        retry_at=now + timedelta(seconds=30),
                    )
                    continue
                status = "sent" if sent else "failed"
            except Exception:
                status = "unknown"
                logger.warning(
                    "[ChatEngine] Reminder delivery unconfirmed (id=%s)", row.id
                )
            await self.repo.transition(row.session_key, row.id, "sending", status)

    async def _run(self) -> None:
        next_prune = datetime.min
        while True:
            try:
                now = datetime.now(timezone.utc).replace(tzinfo=None)  # noqa: UP017
                await self.deliver_due(now)
                if now >= next_prune:
                    await self.repo.prune_reminders(now - timedelta(days=7))
                    next_prune = now + timedelta(days=1)
            except Exception:
                logger.exception("[ChatEngine] Reminder sweep failed")
            await asyncio.sleep(5)
