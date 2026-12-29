from datetime import timedelta

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.dialects.postgresql import insert

from app.shared.domain.utils.id import generate_id
from app.shared.infrastructure.database.outbox import OutboxRepository
from app.todo.domain.repositories.calendar_delete_outbox import ICalendarDeleteOutboxRepository
from app.todo.infrastructure.persistence.models.calendar_delete_outbox_model import (
    CalendarDeleteOutboxModel,
)

_M = CalendarDeleteOutboxModel

# 진행 중이던 push 가 끝날 시간. 일정을 먼저 찾으면 아직 안 만들어져 못 찾고 끝나고, 주인 없는
# 일정을 먼저 지우면 그것을 막 이어 붙이던 다음 push 가 취소할 틈이 없다.
_IN_FLIGHT_PUSH = timedelta(minutes=2)


class CalendarDeleteOutboxRepository(
    OutboxRepository[CalendarDeleteOutboxModel], ICalendarDeleteOutboxRepository
):
    model = _M

    async def add(
        self, user_id: str, google_event_id: str, *, after_push: bool = False
    ) -> None:
        start = func.now() + _IN_FLIGHT_PUSH if after_push else func.now()
        # 같은 일정이 이미 대기 중이면(취소한 회차를 되살렸다 다시 지움 등) 처음부터 다시 센다.
        await self._session.execute(
            insert(_M)
            .values(
                id=generate_id("cdel"),
                user_id=user_id,
                google_event_id=google_event_id,
                next_attempt_at=start,
            )
            .on_conflict_do_update(
                constraint="uq_calendar_delete_outbox_event",
                set_={"attempts": 0, "next_attempt_at": start, "created_at": func.now()},
            )
        )

    async def add_by_todo(self, user_id: str, todo_id: str) -> None:
        start = func.now() + _IN_FLIGHT_PUSH
        await self._session.execute(
            insert(_M)
            .values(
                id=generate_id("cdel"), user_id=user_id, todo_id=todo_id, next_attempt_at=start
            )
            .on_conflict_do_update(
                constraint="uq_calendar_delete_outbox_todo",
                set_={"attempts": 0, "next_attempt_at": start, "created_at": func.now()},
            )
        )

    async def cancel(self, user_id: str, google_event_id: str) -> bool:
        return await self._cancel(user_id, _M.google_event_id == google_event_id)

    async def cancel_by_todo(self, user_id: str, todo_id: str) -> bool:
        return await self._cancel(user_id, _M.todo_id == todo_id)

    async def _cancel(self, user_id: str, target: ColumnElement[bool]) -> bool:
        result = await self._session.execute(
            delete(_M).where(_M.user_id == user_id, target).returning(_M.id)
        )
        return result.first() is not None

    async def pending_event_ids(self, user_id: str) -> set[str]:
        result = await self._session.execute(
            select(_M.google_event_id).where(
                _M.user_id == user_id, _M.google_event_id.is_not(None)
            )
        )
        return {gid for gid in result.scalars() if gid}

    async def pending_todo_ids(self, user_id: str) -> set[str]:
        result = await self._session.execute(
            select(_M.todo_id).where(_M.user_id == user_id, _M.todo_id.is_not(None))
        )
        return {tid for tid in result.scalars() if tid}

    async def drop_all(self, user_id: str) -> None:
        """연결이 끊겨 지울 수 없게 된 것 — 버린다."""
        await self._session.execute(delete(_M).where(_M.user_id == user_id))
