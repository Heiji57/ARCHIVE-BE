"""Summary 생성 전략 — summary_type 별 데이터 소스 정책.

- WEEKLY  : EntriesAndTodosStrategy — 그 주의 entry + (IN_PROGRESS or DONE) todo
- MONTHLY·ANNUAL : DailyRecordsStrategy — 날마다 일일 회고, 회고가 없는 날은 그날의
            (IN_PROGRESS or DONE) todo. 하위 요약은 읽지 않는다.

모든 build_prompt 는 `user_template` 과 `locale` 을 인자로 받는다. 출력 언어는
prompt_builder 의 `_language_for_prompt`(콘텐츠 우선, locale 보조) 가 결정한다.

또한 모든 summary_type 은 해당 기간의 Google Calendar 이벤트(DB 저장본)를 읽어
프롬프트에 read-only 컨텍스트로 주입한다 (`_fetch_calendar_inputs`). worker 에서
Google API 동기 호출은 하지 않는다 — 최신성은 GET /todos 온디맨드 sync 가 담당.
"""
from abc import ABC, abstractmethod
from collections.abc import Callable
from datetime import date, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.google_calendar.domain.models.calendar_event import CalendarEvent
from app.google_calendar.infrastructure.persistence.repositories.calendar_event_repo import (
    CalendarEventRepository,
)
from app.retrospective.domain.models.journal_entry import JournalEntry
from app.retrospective.domain.models.retro_summary import RetroSummary
from app.retrospective.domain.models.value_objects import RetroType, SummaryType
from app.retrospective.infrastructure.ai.prompt_builder import (
    CalendarEventInput,
    build_prompt_annual,
    build_prompt_monthly,
    build_prompt_weekly,
)
from app.retrospective.infrastructure.persistence.repositories.journal_entry_repo import (
    JournalEntryRepository,
)
from app.todo.domain.models.todo import Todo
from app.todo.domain.models.value_objects import TaskStatus
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository


def _event_time_range(event: CalendarEvent) -> str | None:
    """이벤트 시간 범위를 이벤트 자체 tz 기준 "HH:MM–HH:MM" 로. 종일/시간없음은 None."""
    if event.all_day or event.start_at is None:
        return None
    tz = ZoneInfo(event.timezone) if event.timezone else timezone.utc
    out = event.start_at.astimezone(tz).strftime("%H:%M")
    if event.end_at is not None:
        out += "–" + event.end_at.astimezone(tz).strftime("%H:%M")
    return out


async def _fetch_calendar_inputs(
    session: AsyncSession, summary: RetroSummary
) -> list[CalendarEventInput]:
    """요약 기간의 저장된 캘린더 이벤트를 프롬프트 입력으로 매핑.

    백그라운드 worker 에서 Google API 동기 호출(지연/실패 위험)을 피하기 위해
    DB 에 저장된 이벤트만 읽는다 — GET /todos 온디맨드 sync 가 최신성을 유지.
    """
    repo = CalendarEventRepository(session)
    events = await repo.find_by_date_range(
        summary.user_id,
        summary.period_start.isoformat(),
        summary.period_end.isoformat(),
    )
    return [
        CalendarEventInput(
            date_key=e.date_key,
            title=e.title,
            time_range=_event_time_range(e),
            location=e.location,
        )
        for e in events
    ]


# 요약의 소스가 되는 할 일 상태 — 자동 dispatcher 의 빈 기간 판정도 같은 기준을 쓴다.
SOURCE_TODO_STATUSES = (TaskStatus.IN_PROGRESS, TaskStatus.DONE)


async def find_daily_records(
    entry_repo: JournalEntryRepository,
    todo_repo: TodoRepository,
    user_id: str,
    start: date,
    end: date,
) -> tuple[list[JournalEntry], list[Todo]]:
    """월간·연간의 소스 (일일 회고, 회고가 없는 날의 할 일) — 자동 dispatcher 의 빈 기간 판정도
    같은 기준을 쓴다. 본문이 공백뿐인 회고는 없는 것으로 본다. 조회는 기간당 한 번씩이다.
    """
    retros = [
        e
        for e in await entry_repo.find_by_period(user_id, start, end)
        if e.retro_type == RetroType.DAILY and e.content.strip()
    ]
    retro_days = {e.date_key for e in retros}
    todos = await todo_repo.find_by_date_range(user_id, start.isoformat(), end.isoformat())
    return retros, [
        t for t in todos if t.status in SOURCE_TODO_STATUSES and t.date_key not in retro_days
    ]


class SummaryStrategy(ABC):
    @abstractmethod
    async def build_prompt(
        self,
        session: AsyncSession,
        summary: RetroSummary,
        user_template: str,
        locale: str | None = None,
    ) -> str | None:
        """요약할 소스(회고·할일)가 하나도 없으면 None — 호출자는 AI 를 건너뛴다.

        캘린더 일정만 있는 기간도 None 이다. 일정 목록만으로는 회고 요약이 되지 않고
        LLM 이 없는 인사이트를 지어낼 위험이 있다.
        """
        ...


class EntriesAndTodosStrategy(SummaryStrategy):
    """Weekly — entries + 그 주의 IN_PROGRESS / DONE todo 동시 사용."""

    async def build_prompt(
        self,
        session: AsyncSession,
        summary: RetroSummary,
        user_template: str,
        locale: str | None = None,
    ) -> str | None:
        entry_repo = JournalEntryRepository(session)
        todo_repo = TodoRepository(session)

        entries = await entry_repo.find_by_period(
            summary.user_id, summary.period_start, summary.period_end
        )

        # TodoRepository.find_by_date_range 는 YYYY-MM-DD 문자열을 받는다.
        todos_raw = await todo_repo.find_by_date_range(
            summary.user_id,
            summary.period_start.isoformat(),
            summary.period_end.isoformat(),
        )
        todos = [
            t for t in todos_raw
            if t.status in SOURCE_TODO_STATUSES
        ]
        if not entries and not todos:
            return None

        calendar_events = await _fetch_calendar_inputs(session, summary)

        return build_prompt_weekly(
            entries, todos, user_template, locale, calendar_events
        )


class DailyRecordsStrategy(SummaryStrategy):
    """Monthly·Annual — 날마다 일일 회고, 없으면 그날의 할 일."""

    def __init__(self, build: Callable[..., str]) -> None:
        self._build = build

    async def build_prompt(
        self,
        session: AsyncSession,
        summary: RetroSummary,
        user_template: str,
        locale: str | None = None,
    ) -> str | None:
        retros, todos = await find_daily_records(
            JournalEntryRepository(session),
            TodoRepository(session),
            summary.user_id,
            summary.period_start,
            summary.period_end,
        )
        if not retros and not todos:
            return None

        calendar_events = await _fetch_calendar_inputs(session, summary)

        return self._build(
            summary.period_start, retros, todos, user_template, locale, calendar_events
        )


def get_strategy(summary_type: SummaryType) -> SummaryStrategy:
    if summary_type == SummaryType.WEEKLY:
        return EntriesAndTodosStrategy()
    if summary_type == SummaryType.MONTHLY:
        return DailyRecordsStrategy(build_prompt_monthly)
    if summary_type == SummaryType.ANNUAL:
        return DailyRecordsStrategy(build_prompt_annual)
    raise ValueError(f"Unknown summary type: {summary_type}")
