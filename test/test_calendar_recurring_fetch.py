"""Google 일정 조회 모양 + 첫 연결 직후 sync 재시도.

- `list_events` 는 반복을 펼치지 않는다(singleEvents 없음) — 처음과 증분이 같은 모양.
- 반복 원본은 recurrence, 수정·취소된 회차는 recurring_event_id + 원래 슬롯을 싣는다.
- `list_instances`: 원본이 그사이 지워졌으면(404/410) 빈 목록 — 동기화를 멈추지 않는다.
- 연결 콜백이 맡긴 sync 가 연결 커밋보다 먼저 돌면 잠깐 뒤 다시 맡긴다(최대 횟수까지).
"""

from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest

from app.google_calendar.infrastructure.api import google_calendar_client as client_mod
from app.google_calendar.infrastructure.api.google_calendar_client import (
    GoogleCalendarApiClient,
)
from app.shared.infrastructure.config.settings import get_settings

_KST = timezone(timedelta(hours=9))


def _client(handler) -> GoogleCalendarApiClient:
    api = GoogleCalendarApiClient(get_settings().google_calendar)
    api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return api


async def test_list_events_does_not_expand_recurring_and_parses_series_fields():
    seen: list[httpx.QueryParams] = []
    items = [
        {
            "id": "m1",
            "status": "confirmed",
            "summary": "대방어 회의",
            "start": {"dateTime": "2026-08-24T22:00:00+09:00", "timeZone": "Asia/Seoul"},
            "end": {"dateTime": "2026-08-24T23:00:00+09:00", "timeZone": "Asia/Seoul"},
            "recurrence": ["RRULE:FREQ=WEEKLY;INTERVAL=1"],
        },
        {
            "id": "m1_20261012T130000Z",
            "status": "confirmed",
            "summary": "대방어 회의",
            "start": {"dateTime": "2026-10-13T21:00:00+09:00", "timeZone": "Asia/Seoul"},
            "end": {"dateTime": "2026-10-13T22:00:00+09:00", "timeZone": "Asia/Seoul"},
            "recurringEventId": "m1",
            "originalStartTime": {"dateTime": "2026-10-12T22:00:00+09:00"},
        },
        {
            "id": "m1_20261026T130000Z",
            "status": "cancelled",
            "recurringEventId": "m1",
            "originalStartTime": {"dateTime": "2026-10-26T22:00:00+09:00"},
        },
        {
            "id": "allday_20261103",
            "status": "cancelled",
            "recurringEventId": "allday",
            "originalStartTime": {"date": "2026-11-03"},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params)
        return httpx.Response(200, json={"items": items, "nextSyncToken": "st"})

    api = _client(handler)
    full = await api.list_events("tok", time_min="a", time_max="b")
    await api.list_events("tok", sync_token="st")

    assert all("singleEvents" not in p for p in seen)
    assert seen[0]["showDeleted"] == "false" and seen[1]["syncToken"] == "st"
    master, moved, gone, allday = full.events
    assert master.recurrence == ("RRULE:FREQ=WEEKLY;INTERVAL=1",)
    assert master.recurring_event_id is None
    assert moved.recurring_event_id == "m1" and moved.recurrence is None
    assert moved.original_start_at == datetime(2026, 10, 12, 22, 0, tzinfo=_KST)
    assert moved.original_date_key == "2026-10-12" and moved.date_key == "2026-10-13"
    assert gone.status == "cancelled" and gone.recurring_event_id == "m1"
    assert gone.original_start_at == datetime(2026, 10, 26, 13, 0, tzinfo=UTC)
    assert allday.original_start_at is None and allday.original_date_key == "2026-11-03"


@pytest.mark.parametrize("status", [404, 410])
async def test_list_instances_of_missing_master_is_empty(status):
    api = _client(lambda request: httpx.Response(status, json={}))
    assert await api.list_instances("tok", "gone", time_min="a", time_max="b") == []


async def test_list_instances_uses_instances_endpoint():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"items": []})

    await _client(handler).list_instances("tok", "m1", time_min="a", time_max="b")
    assert paths == ["/calendar/v3/calendars/primary/events/m1/instances"]
    assert client_mod._CALENDAR_INSTANCES_URL.endswith("/events/{event_id}/instances")


# ── 첫 연결 직후 sync 재시도 ─────────────────────────────────────────────────


class _NoConnectionUseCase:
    def __init__(self, **kwargs) -> None:
        pass

    async def execute(self, user_id, force=False):
        return None


class _Factory:
    def begin(self):
        return self

    async def __aenter__(self):
        return object()

    async def __aexit__(self, *exc):
        return False


class _Redis:
    async def aclose(self):
        pass


@pytest.fixture
def worker(monkeypatch):
    from app.worker.tasks import sync_calendars

    enqueued: list[dict] = []
    pushed: list[str] = []

    async def _push(*args, **kwargs):
        pushed.append(args[3])

    monkeypatch.setattr(sync_calendars, "SyncCalendarEventsUseCase", _NoConnectionUseCase)
    monkeypatch.setattr(sync_calendars, "get_worker_session_factory", lambda: _Factory())
    monkeypatch.setattr(sync_calendars.Redis, "from_url", lambda *a, **k: _Redis())
    monkeypatch.setattr(sync_calendars, "run_batch_push", _push)
    monkeypatch.setattr(
        sync_calendars.sync_user_calendar_task,
        "apply_async",
        lambda **kw: enqueued.append(kw),
    )
    return sync_calendars, enqueued, pushed


async def _run(task, *args, **kwargs):
    # celery 태스크 객체의 원래 코루틴 함수를 직접 부른다.
    return await task.run(*args, **kwargs)


async def test_connection_not_yet_visible_retries_later(worker):
    mod, enqueued, pushed = worker

    await _run(mod.sync_user_calendar_task, "u", expect_connection=True)

    assert enqueued == [
        {
            "args": ["u"],
            "kwargs": {"expect_connection": True, "attempt": 1},
            "countdown": mod.CONNECTION_WAIT_SECONDS,
            "queue": "calendar",
        }
    ]
    assert pushed == []


async def test_retries_stop_after_limit(worker):
    mod, enqueued, _ = worker

    await _run(
        mod.sync_user_calendar_task,
        "u",
        expect_connection=True,
        attempt=mod.CONNECTION_WAIT_RETRIES,
    )

    assert enqueued == []


async def test_periodic_sync_without_connection_does_not_retry(worker):
    mod, enqueued, pushed = worker

    await _run(mod.sync_user_calendar_task, "u")

    assert enqueued == [] and pushed == ["u"]
