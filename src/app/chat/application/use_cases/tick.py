"""1분마다 연결 하나씩: 일정 알림, 빈 시간 추천, 회고 알림 선점.

하루 한 번·할 일마다 한 번은 조건부 UPDATE 와 유일 키로 선점하고, **커밋한 뒤** 보낸다
(at-most-once). 방해 금지 때 일정 알림·빈 시간 추천은 버리고 회고 알림은 끝난 뒤에 보낸다.
"""

import math
from datetime import UTC, datetime, timedelta

from app.chat.application import render
from app.chat.application.ports import (
    ChatRetroPort,
    ChatTodo,
    ChatTodoPort,
    MessengerPort,
    RetroJobQueue,
    SuggestionPort,
    Transaction,
)
from app.chat.application.use_cases.context import UserView, UserViews
from app.chat.application.use_cases.sender import ChatSender
from app.chat.domain.models.chat import ChatConnection, ChatDelivery
from app.chat.domain.repositories.repository import IChatRepository
from app.chat.domain.services import timing
from app.settings.domain.models.preferences import parse_hhmm
from app.shared.domain.utils.id import generate_id

_CLOSED = ("done", "cancelled")


class ChatTickUseCase:
    def __init__(
        self,
        repo: IChatRepository,
        todos: ChatTodoPort,
        suggestions: SuggestionPort,
        retros: ChatRetroPort,
        messenger: MessengerPort,
        sender: ChatSender,
        jobs: RetroJobQueue,
        views: UserViews,
        tx: Transaction,
    ) -> None:
        self._repo = repo
        self._todos = todos
        self._suggestions = suggestions
        self._retros = retros
        self._messenger = messenger
        self._sender = sender
        self._jobs = jobs
        self._views = views
        self._tx = tx

    async def run(self, connection_id: str, now: datetime) -> None:
        connection = await self._repo.find_by_id(connection_id)
        if connection is None or connection.status != "ok":
            return
        view = await self._views.of(connection.user_id)
        local = now.astimezone(view.tz)
        quiet = view.settings.quiet_hours.contains(local)
        if connection.schedule_enabled:
            await self._reminders(connection, view, now, quiet)
        if connection.free_slot_enabled and not quiet:
            await self._free_slot(connection, view, now)
        if connection.retro_enabled:
            await self._retro(connection, view, now)

    def _delivery(
        self, connection: ChatConnection, kind: str, now: datetime, payload: dict[str, object]
    ) -> ChatDelivery:
        return ChatDelivery(
            id=generate_id("chatd"),
            connection_id=connection.id,
            user_id=connection.user_id,
            kind=kind,  # type: ignore[arg-type]
            payload=payload,
            created_at=now,
        )

    # ── 1. 일정 알림 ──

    async def _reminders(
        self, connection: ChatConnection, view: UserView, now: datetime, quiet: bool
    ) -> None:
        today = now.astimezone(view.tz).date()
        # 어제~내일 — 자정 바로 앞뒤에 시작하는 일과 다른 시간대에서 만든 일도 시각으로 본다.
        todos = await self._todos.list_between(
            connection.user_id, today - timedelta(days=1), today + timedelta(days=1)
        )
        due: dict[datetime, list[ChatTodo]] = {}
        for todo in todos:
            if (
                todo.start is not None
                and todo.status not in _CLOSED
                and timing.reminder_due(todo.start, now, connection.lead_minutes)
                and await self._repo.claim_reminder(connection.id, todo.key, todo.start)
            ):
                due.setdefault(todo.start.astimezone(UTC), []).append(todo)
        if quiet or not due:
            await self._tx.commit()  # 방해 금지면 선점만 남기고 버린다
            return
        batches: list[tuple[ChatDelivery, dict[str, object]]] = []
        for start, group in sorted(due.items()):
            group = group[: render.MAX_REMINDERS]
            ends = {t.end for t in group}
            payload: dict[str, object] = {
                "minutes": max(0, math.ceil((start - now).total_seconds() / 60)),
                "when": render.span(start, ends.pop() if len(ends) == 1 else None, view.tz),
                "todos": [
                    {"id": t.id, "title": t.title, "status": t.status, "date_key": t.date_key}
                    for t in group
                ],
            }
            delivery = self._delivery(connection, "schedule", now, payload)
            await self._repo.add_delivery(delivery)
            batches.append((delivery, payload))
        await self._tx.commit()
        for delivery, payload in batches:
            message = render.schedule_message(delivery.id, payload, view.t, self._messenger.escape)
            # 일시 실패는 그 묶음만 버리고 다음으로. 막혔으면 더 보낼 수 없다.
            if await self._sender.send(connection, delivery, message) == "blocked":
                return

    # ── 2. 빈 시간 추천 ──

    async def _free_slot(self, connection: ChatConnection, view: UserView, now: datetime) -> None:
        local = now.astimezone(view.tz)
        day = local.date()
        hours = view.settings.work_schedule.hours_on(day)
        if hours is None:
            return
        work_start = datetime.combine(day, parse_hhmm(hours.start), view.tz)
        work_end = datetime.combine(day, parse_hhmm(hours.end), view.tz)
        if not work_start <= local < work_end:
            return
        sent_today = connection.free_count if connection.free_day == day else 0
        if sent_today >= timing.FREE_PER_DAY or (
            connection.free_sent_at is not None
            and now - connection.free_sent_at < timing.FREE_SPACING
        ):
            return
        todos = await self._todos.list_between(connection.user_id, day - timedelta(days=1), day)
        busy = [
            (t.start, t.end)
            for t in todos
            if t.start is not None and t.end is not None and t.status != "cancelled"
        ]
        gap = timing.gap_starting(busy, work_start, work_end, local)
        if gap is None or not await self._repo.claim_free_check(connection.id, gap[0]):
            return
        picked = await self._suggestions.pick(connection.user_id, day, now, gap[1], set())
        if picked is None or not await self._repo.claim_free_send(
            connection.id, day, now, timing.FREE_PER_DAY, timing.FREE_SPACING
        ):
            await self._tx.commit()  # 추천할 것이 없으면 침묵
            return
        payload: dict[str, object] = {
            "suggestion_id": picked.id,
            "seen": [picked.todo_id],
            "until": render.clock(gap[1], view.tz),
            "until_at": gap[1].isoformat(),
            "title": picked.title,
            "when": render.span(*picked.slot, view.tz) if picked.slot else "",
            "slot": [x.isoformat() for x in picked.slot] if picked.slot else None,
            "overdue": picked.kind == "overdue",
        }
        delivery = self._delivery(connection, "free_slot", now, payload)
        await self._repo.add_delivery(delivery)
        await self._tx.commit()
        await self._sender.send(
            connection,
            delivery,
            render.free_slot_message(delivery.id, payload, view.t, self._messenger.escape),
        )

    # ── 3. 회고 알림 ──

    async def _retro(self, connection: ChatConnection, view: UserView, now: datetime) -> None:
        target = timing.retro_target(
            now.astimezone(view.tz),
            connection.retro_at,
            view.settings.quiet_hours,
            connection.retro_sent_date,
        )
        if target is None or not await self._repo.claim_retro(connection.id, target):
            return
        if await self._retros.exists(connection.user_id, target.isoformat()):
            await self._tx.commit()
            return
        delivery = self._delivery(connection, "retro", now, {"date": target.isoformat()})
        delivery.state = "pending"
        await self._repo.add_delivery(delivery)
        await self._tx.commit()
        self._jobs.enqueue(delivery.id)
