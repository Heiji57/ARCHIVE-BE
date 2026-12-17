"""Google → ARCHIVE 가져오기 — 다른 ARCHIVE 환경의 표시, 반복 일정.

대상: `SyncCalendarEventsUseCase` (pull-sync).

- archiveTodoId 표시가 있어도 그 할 일이 이 사용자에게 없으면 Google 원본처럼 가져온다.
  있으면(휴지통 포함) 지금처럼 건너뛴다.
- 반복 원본 → 시리즈 base(규칙), 같은 동기화의 수정 회차 → 예외 row, 취소 회차 → 취소 예외 row.
- ARCHIVE 규칙으로 못 옮기는 반복 → 기간 안 회차를 하나씩(이미 있는 회차는 건너뜀).
- 이미 있던 시리즈: 수정 회차는 무시(ARCHIVE 가 원본), 취소 회차는 자동 삭제 설정을 따른다.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

from app.google_calendar.application.use_cases.sync_calendar_events import (
    SyncCalendarEventsUseCase,
)
from app.google_calendar.domain.models.calendar_connection import GoogleCalendarConnection
from app.google_calendar.infrastructure.api.google_calendar_client import (
    CalendarEventsPage,
    RawCalendarEvent,
)
from app.todo.domain.models.todo import RecurrenceRule, Todo
from app.todo.domain.models.value_objects import TaskStatus

_NOW = datetime.now(UTC)
_KST = timezone(timedelta(hours=9))


def _raw(gid: str, **kw) -> RawCalendarEvent:
    start = kw.pop("start", datetime(2026, 8, 24, 22, 0, tzinfo=_KST))
    base = dict(
        google_event_id=gid,
        calendar_id="primary",
        title="대방어 회의",
        description=None,
        location=None,
        start_at=start,
        end_at=start + timedelta(hours=1) if start else None,
        all_day=False,
        date_key=start.date().isoformat() if start else "",
        timezone="Asia/Seoul",
        status="confirmed",
        html_link=None,
        organizer_self=True,
    )
    base.update(kw)
    return RawCalendarEvent(**base)  # type: ignore[arg-type]


def _instance(master: str, original: datetime, **kw) -> RawCalendarEvent:
    stamp = original.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return _raw(
        f"{master}_{stamp}",
        recurring_event_id=master,
        original_start_at=original,
        original_date_key=original.date().isoformat(),
        **kw,
    )


def _cancelled_instance(master: str, original: datetime) -> RawCalendarEvent:
    return _instance(master, original, status="cancelled", start=None, title="")


class _Conn:
    def __init__(self) -> None:
        self.conn = GoogleCalendarConnection(
            id="gcc_1",
            user_id="u",
            google_user_id="g",
            access_token="tok",
            refresh_token="r",
            token_expires_at=_NOW + timedelta(hours=1),
            scope="s",
            created_at=_NOW,
        )

    async def find_by_user_id(self, user_id):
        return self.conn

    async def save(self, conn):
        return conn


class _Events:
    async def delete_by_google_ids(self, user_id, ids):
        pass


class _Api:
    def __init__(self, events, instances=None) -> None:
        self.events = events
        self.instances = instances or []
        self.instance_calls: list[str] = []

    async def list_events(self, *a, **kw):
        return CalendarEventsPage(self.events, "next")

    async def list_instances(self, access_token, event_id, *, time_min, time_max):
        self.instance_calls.append(event_id)
        return self.instances


class _Todos:
    def __init__(self, existing=(), owned=()) -> None:
        self.rows: list[Todo] = list(existing)
        self.owned = set(owned)
        self.owned_queries: list[list[str]] = []

    async def find_owned_ids(self, user_id, ids):
        self.owned_queries.append(list(ids))
        return self.owned & set(ids)

    async def find_by_google_event_ids(self, user_id, ids):
        return [t for t in self.rows if t.google_event_id in set(ids)]

    async def create_from_calendar_event(self, todo):
        for t in self.rows:
            if t.google_event_id == todo.google_event_id or (
                todo.series_id
                and t.series_id == todo.series_id
                and t.original_date_key == todo.original_date_key
            ):
                return None
        self.rows.append(todo)
        return todo

    async def set_external_origin(self, *a):
        pass

    def created(self, existing=0):
        return self.rows[existing:]


class _Settings:
    def __init__(self, auto_delete: bool) -> None:
        self.auto_delete = auto_delete

    async def find_by_user_id(self, user_id):
        return SimpleNamespace(calendar_auto_delete_todo=self.auto_delete)


async def _sync(api, todos, auto_delete=False):
    config = SimpleNamespace(
        calendar_sync_staleness_seconds=0,
        calendar_initial_window_days=30,
        calendar_future_window_days=30,
    )
    uc = SyncCalendarEventsUseCase(
        _Conn(), _Events(), api, config, todos, _Settings(auto_delete)  # type: ignore[arg-type]
    )
    await uc.execute("u", force=True)


# ── 다른 ARCHIVE 환경의 표시 ─────────────────────────────────────────────────


async def test_event_tagged_by_another_archive_is_imported():
    todos = _Todos()
    await _sync(_Api([_raw("ev1", archive_todo_id="todo_from_dev_db")]), todos)

    [row] = todos.created()
    assert row.google_event_id == "ev1" and row.external_origin == "google"
    assert todos.owned_queries == [["todo_from_dev_db"]]


async def test_event_tagged_with_own_todo_is_skipped_even_if_trashed():
    # find_owned_ids 는 휴지통 행도 포함한다 — 지운 할 일이 되살아나지 않는다.
    todos = _Todos(owned={"todo_mine"})
    await _sync(_Api([_raw("ev1", archive_todo_id="todo_mine")]), todos)

    assert todos.created() == []


async def test_no_tagged_events_skips_owned_lookup():
    todos = _Todos()
    await _sync(_Api([_raw("ev1")]), todos)
    assert todos.owned_queries == []


# ── 반복 일정 ────────────────────────────────────────────────────────────────


async def test_recurring_master_becomes_series_with_exceptions():
    master = "m1"
    moved_from = datetime(2026, 10, 12, 22, 0, tzinfo=_KST)
    moved_to = datetime(2026, 10, 13, 21, 0, tzinfo=_KST)
    cancelled = datetime(2026, 10, 26, 22, 0, tzinfo=_KST)
    events = [
        # 회차가 원본보다 먼저 와도 원본을 먼저 처리한다.
        _instance(master, moved_from, start=moved_to, title="대방어 회의(화)"),
        _cancelled_instance(master, cancelled),
        _raw(master, recurrence=("RRULE:FREQ=WEEKLY;INTERVAL=1",), archive_todo_id="todo_dev"),
    ]
    todos = _Todos()
    await _sync(_Api(events), todos)

    base, moved, gone = todos.created()
    assert base.recurrence_rule == RecurrenceRule(unit="week", interval=1)
    assert base.is_series_base and base.google_event_id == master
    assert base.date_key == "2026-08-24" and base.external_origin == "google"

    assert moved.series_id == base.id
    assert moved.original_date_key == "2026-10-12" and moved.date_key == "2026-10-13"
    assert moved.original_start_time == moved_from and moved.start_time == moved_to
    assert moved.master_google_event_id == master and moved.title == "대방어 회의(화)"
    assert moved.status == TaskStatus.NOT_START and moved.external_origin == "google"

    assert gone.series_id == base.id and gone.status == TaskStatus.CANCELLED
    assert gone.original_date_key == "2026-10-26" and gone.date_key == "2026-10-26"
    assert gone.start_time == datetime(2026, 10, 26, 13, 0, tzinfo=UTC)


async def test_unsupported_rule_imports_instances_one_by_one():
    master = "m2"
    first = datetime(2026, 12, 1, 9, 0, tzinfo=_KST)
    second = datetime(2026, 12, 2, 9, 0, tzinfo=_KST)
    known = replace(_instance(master, first), organizer_self=None)
    instances = [known, replace(_instance(master, second), organizer_self=None)]
    existing = Todo(
        id="todo_known",
        user_id="u",
        title="t",
        status=TaskStatus.NOT_START,
        date_key="2026-12-01",
        created_at=_NOW,
        google_event_id=known.google_event_id,
        external_origin="google",
    )
    todos = _Todos(existing=[existing])
    api = _Api([_raw(master, recurrence=("RRULE:FREQ=DAILY;COUNT=3",))], instances)
    await _sync(api, todos)

    assert api.instance_calls == [master]
    [row] = todos.created(existing=1)
    assert row.google_event_id == instances[1].google_event_id
    assert row.series_id is None and row.recurrence_rule is None
    assert row.external_origin == "google"  # 회차는 원본의 주최 정보를 잇는다


def _existing_series() -> Todo:
    return Todo(
        id="todo_base",
        user_id="u",
        title="대방어 회의",
        status=TaskStatus.NOT_START,
        date_key="2026-08-24",
        start_time=datetime(2026, 8, 24, 13, 0, tzinfo=UTC),
        timezone="Asia/Seoul",
        created_at=_NOW,
        recurrence_rule=RecurrenceRule(unit="week", interval=1),
        google_event_id="m3",
        external_origin="google",
    )


async def test_modified_occurrence_of_existing_series_is_ignored():
    todos = _Todos(existing=[_existing_series()])
    original = datetime(2026, 12, 21, 22, 0, tzinfo=_KST)
    await _sync(_Api([_instance("m3", original, title="바뀐 제목")]), todos)

    assert todos.created(existing=1) == []


async def test_cancelled_occurrence_of_existing_series_follows_auto_delete():
    original = datetime(2026, 12, 21, 22, 0, tzinfo=_KST)

    off = _Todos(existing=[_existing_series()])
    await _sync(_Api([_cancelled_instance("m3", original)]), off, auto_delete=False)
    assert off.created(existing=1) == []

    on = _Todos(existing=[_existing_series()])
    await _sync(_Api([_cancelled_instance("m3", original)]), on, auto_delete=True)
    [row] = on.created(existing=1)
    assert row.series_id == "todo_base" and row.status == TaskStatus.CANCELLED
    assert row.original_date_key == "2026-12-21"


async def test_all_day_series_uses_dates_for_slots():
    master = "allday"
    events = [
        _raw(
            master,
            start=None,
            all_day=True,
            date_key="2026-11-02",
            timezone=None,
            recurrence=("RRULE:FREQ=WEEKLY;BYDAY=MO",),
        ),
        _instance(master, datetime(2026, 11, 9, tzinfo=_KST), status="cancelled", start=None),
    ]
    # 종일 회차는 원래 시작 시각이 없고 날짜만 있다.
    events[1] = replace(events[1], original_start_at=None, original_date_key="2026-11-09")
    todos = _Todos()
    await _sync(_Api(events), todos)

    base, gone = todos.created()
    assert base.date_key == "2026-11-02" and base.start_time is None
    assert base.recurrence_rule == RecurrenceRule(unit="week", interval=1, weekdays=(0,))
    assert gone.status == TaskStatus.CANCELLED and gone.original_date_key == "2026-11-09"
    assert gone.original_start_time is None and gone.start_time is None


async def test_master_blocked_by_existing_row_skips_its_occurrences():
    # 원본 gid 를 다른 행(예: 휴지통 — 조회에는 안 보임)이 차지해 INSERT 가 None 이면
    # 그 회차를 흩어진 일회성 할 일로 가져오지 않는다.
    master = "m_trashed"

    class _Blocked(_Todos):
        async def create_from_calendar_event(self, todo):
            if todo.google_event_id == master:
                return None
            return await super().create_from_calendar_event(todo)

    original = datetime(2026, 12, 21, 22, 0, tzinfo=_KST)
    events = [
        _raw(master, recurrence=("RRULE:FREQ=WEEKLY",)),
        _instance(master, original, start=original + timedelta(hours=1)),
        _cancelled_instance(master, original + timedelta(days=7)),
    ]
    todos = _Blocked()
    await _sync(_Api(events), todos, auto_delete=True)

    assert todos.created() == []
