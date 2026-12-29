from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncSession

from app.todo.domain.repositories.calendar_delete_outbox import ICalendarDeleteOutboxRepository
from app.todo.infrastructure.persistence.repositories.calendar_delete_outbox_repo import (
    CalendarDeleteOutboxRepository,
)


class TodoProvider(Provider):
    """할 일 모듈 — 예전부터 있던 todo 리포지터리·유스케이스는 아직 SharedProvider 쪽에 있다."""

    scope = Scope.REQUEST

    @provide
    def calendar_delete_outbox(self, session: AsyncSession) -> ICalendarDeleteOutboxRepository:
        return CalendarDeleteOutboxRepository(session)
