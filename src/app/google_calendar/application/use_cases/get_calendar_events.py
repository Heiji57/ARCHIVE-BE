from datetime import datetime, timezone

from app.google_calendar.application.ports import CalendarSyncScheduler
from app.google_calendar.domain.models.calendar_event import CalendarEvent
from app.google_calendar.domain.repositories.repository import (
    ICalendarEventRepository,
    IGoogleCalendarConnectionRepository,
)


class GetCalendarEventsUseCase:
    """날짜 범위의 캘린더 이벤트 조회 (+ stale 하면 백그라운드 sync 요청).

    GET /todos 와 GET /calendar/events 양쪽에서 사용. 미연결 사용자는 빈 리스트.
    마지막 sync 가 staleness 보다 오래됐으면 Google 증분 동기화를 **백그라운드에 맡기고**
    (`CalendarSyncScheduler` → `worker.sync_user_calendar`) 지금 DB 에 있는 값으로 바로 답한다 —
    요청 안에서 Google 을 기다리지 않는다(첫 화면 지연 수백 ms 제거). 그래서 Google 에서
    막 만든 일정은 워커가 끝난 뒤의 다음 조회부터 보인다.

    실제 조회가 일어난 사용자는 `last_active_at` 을 갱신해 "활성 사용자"로 표시한다 —
    백그라운드 주기 sync 가 이 사용자만 동기화한다(비활성 사용자 polling 제거).
    """

    def __init__(
        self,
        event_repo: ICalendarEventRepository,
        connection_repo: IGoogleCalendarConnectionRepository,
        sync_scheduler: CalendarSyncScheduler,
        staleness_seconds: int,
    ) -> None:
        self._event_repo = event_repo
        self._connection_repo = connection_repo
        self._sync_scheduler = sync_scheduler
        self._staleness_seconds = staleness_seconds

    async def execute(
        self, user_id: str, from_date: str, to_date: str
    ) -> list[CalendarEvent]:
        connection = await self._connection_repo.find_by_user_id(user_id)
        if connection is None:
            return []
        now = datetime.now(timezone.utc)
        await self._connection_repo.touch_last_active(user_id, now)
        # needs_reauth 면 sync 해도 토큰 갱신이 안 된다 — FE 가 재연결을 유도한다.
        if not connection.needs_reauth and connection.is_sync_stale(now, self._staleness_seconds):
            await self._sync_scheduler.request_sync(user_id)
        return await self._event_repo.find_by_date_range(user_id, from_date, to_date)
