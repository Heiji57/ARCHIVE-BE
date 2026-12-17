"""`GET /todos` 의 캘린더 sync 를 백그라운드로.

대상: `GetCalendarEventsUseCase` + `CeleryCalendarSyncScheduler`.

- stale 하면 sync 를 맡기기만 하고 Google 을 부르지 않는다. 저장된 값으로 바로 답한다.
- 최근에 sync 했거나 needs_reauth 면 맡기지 않는다. 미연결이면 빈 목록, 아무것도 안 한다.
- 조회한 사용자는 last_active_at 이 갱신된다(백그라운드 주기 sync 대상).
- 스케줄러: 락 TTL 안의 중복 요청은 한 번만 넣는다. 락 저장소 장애면 락 없이 넣는다.
  브로커 장애는 요청에 예외로 올라오지 않는다.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from kombu.exceptions import OperationalError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.google_calendar.application.use_cases.get_calendar_events import (
    GetCalendarEventsUseCase,
)
from app.google_calendar.domain.models.calendar_connection import GoogleCalendarConnection
from app.google_calendar.infrastructure.sync import celery_sync_scheduler
from app.google_calendar.infrastructure.sync.celery_sync_scheduler import (
    CeleryCalendarSyncScheduler,
)

_STALENESS = 120


def _conn(last_synced_at: datetime | None, needs_reauth: bool = False) -> GoogleCalendarConnection:
    return GoogleCalendarConnection(
        id="gcc_1",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        user_id="usr_1",
        google_user_id="g1",
        access_token="at",
        refresh_token="rt",
        token_expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        scope="calendar",
        last_synced_at=last_synced_at,
        needs_reauth=needs_reauth,
    )


class _Connections:
    def __init__(self, conn: GoogleCalendarConnection | None) -> None:
        self.conn = conn
        self.touched: list[str] = []

    async def find_by_user_id(self, user_id):
        return self.conn

    async def touch_last_active(self, user_id, now):
        self.touched.append(user_id)


class _Events:
    async def find_by_date_range(self, user_id, from_date, to_date):
        return ["stored-event"]


class _Scheduler:
    def __init__(self) -> None:
        self.requested: list[str] = []

    async def request_sync(self, user_id):
        self.requested.append(user_id)


def _use_case(conn):
    connections, scheduler = _Connections(conn), _Scheduler()
    uc = GetCalendarEventsUseCase(_Events(), connections, scheduler, _STALENESS)  # type: ignore[arg-type]
    return uc, connections, scheduler


def _ago(seconds: int) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


@pytest.mark.parametrize("last_synced_at", [None, _ago(_STALENESS + 5)])
async def test_stale_connection_requests_background_sync_and_returns_stored(last_synced_at):
    uc, connections, scheduler = _use_case(_conn(last_synced_at))

    out = await uc.execute("usr_1", "2026-12-01", "2026-12-31")

    assert out == ["stored-event"]
    assert scheduler.requested == ["usr_1"]
    assert connections.touched == ["usr_1"]


async def test_fresh_connection_does_not_request_sync():
    uc, connections, scheduler = _use_case(_conn(_ago(10)))

    await uc.execute("usr_1", "2026-12-01", "2026-12-31")

    assert scheduler.requested == []
    assert connections.touched == ["usr_1"]


async def test_needs_reauth_does_not_request_sync():
    uc, _, scheduler = _use_case(_conn(None, needs_reauth=True))

    await uc.execute("usr_1", "2026-12-01", "2026-12-31")

    assert scheduler.requested == []


async def test_not_connected_returns_empty_without_side_effects():
    uc, connections, scheduler = _use_case(None)

    assert await uc.execute("usr_1", "2026-12-01", "2026-12-31") == []
    assert scheduler.requested == [] and connections.touched == []


# ── 스케줄러 ────────────────────────────────────────────────────────────────


class _LockRedis:
    def __init__(self, fail: bool = False) -> None:
        self.keys: dict[str, int] = {}
        self.fail = fail

    async def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise RedisConnectionError("down")
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(celery_sync_scheduler, "_enqueue", calls.append)
    return calls


async def _drain() -> None:
    # run_in_executor 로 넘긴 작업이 끝나기를 기다린다.
    for _ in range(50):
        await asyncio.sleep(0.01)


async def test_duplicate_requests_within_lock_enqueue_once(enqueued):
    redis = _LockRedis()
    scheduler = CeleryCalendarSyncScheduler(redis, _STALENESS)  # type: ignore[arg-type]

    await asyncio.gather(*(scheduler.request_sync("usr_1") for _ in range(3)))
    await _drain()

    assert enqueued == ["usr_1"]
    assert redis.keys == {"calsync:requested:usr_1": _STALENESS}


async def test_lock_store_failure_still_enqueues(enqueued):
    scheduler = CeleryCalendarSyncScheduler(_LockRedis(fail=True), _STALENESS)  # type: ignore[arg-type]

    await scheduler.request_sync("usr_1")
    await _drain()

    assert enqueued == ["usr_1"]


async def test_broker_failure_is_swallowed(monkeypatch):
    from app.worker.tasks import sync_calendars

    def _boom(*args, **kwargs):
        raise OperationalError("broker down")

    monkeypatch.setattr(sync_calendars.sync_user_calendar_task, "apply_async", _boom)

    celery_sync_scheduler._enqueue("usr_1")  # 예외가 올라오지 않는다


def test_unexpected_enqueue_error_is_logged_not_raised(monkeypatch):
    from app.worker.tasks import sync_calendars

    def _bug(*args, **kwargs):
        raise TypeError("bug")

    monkeypatch.setattr(sync_calendars.sync_user_calendar_task, "apply_async", _bug)

    celery_sync_scheduler._enqueue("usr_1")  # 버려진 future 에 묻히지 않고 여기서 기록된다


def test_scheduler_is_app_scoped_singleton():
    """요청마다 Redis 클라이언트(커넥션 풀)를 새로 만들지 않는다."""
    import inspect

    from app.shared.infrastructure.container import providers

    src = inspect.getsource(providers.AppProvider)
    assert "def calendar_sync_scheduler" in src
    assert "def calendar_sync_scheduler" not in inspect.getsource(providers.RequestProvider)
