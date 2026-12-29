"""outbox — Google 일정 삭제·외부 토큰 철회·사라진 자동 요약 다시 보내기(실제 Postgres).

DB 변경과 같은 트랜잭션에 '할 일' 을 적고, 커밋된 것만 실행한다. 롤백되면 아무 일도 없고,
실패하면 남아서 다시 한다. 지우기 전에 할 일을 되살리면 삭제를 취소하고 Google 연결을 지킨다.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
import structlog
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.infrastructure.adapters.todo_adapter import TodoAdapter
from app.auth.infrastructure.persistence.repositories.token_revocation_repo import (
    TokenRevocationRepository,
)
from app.calendars.infrastructure.persistence.repositories.calendar_repo import CalendarRepository
from app.google_calendar.application.services.calendar_push_service import PushOutcome
from app.google_calendar.application.use_cases.sync_calendar_events import (
    SyncCalendarEventsUseCase,
)
from app.google_calendar.domain.exceptions.exceptions import CalendarApiUnavailableException
from app.google_calendar.infrastructure.api.google_calendar_client import (
    CalendarEventsPage,
    GoogleCalendarApiClient,
    RawCalendarEvent,
)
from app.google_calendar.infrastructure.persistence.repositories.calendar_connection_repo import (
    GoogleCalendarConnectionRepository,
)
from app.google_calendar.infrastructure.persistence.repositories.calendar_event_repo import (
    CalendarEventRepository,
)
from app.retrospective.domain.models.value_objects import SummaryType
from app.shared.domain.context.user_context import UserContext
from app.todo.application.use_cases.delete_todo import DeleteTodoUseCase
from app.todo.application.use_cases.trash import TodoTrashUseCase
from app.todo.infrastructure.persistence.repositories.calendar_delete_outbox_repo import (
    CalendarDeleteOutboxRepository,
)
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository
from app.todo.presentation.router import delete_todo
from app.topic.infrastructure.persistence.repositories.chunk_repo import TodoEmbeddingRepository
from app.worker.outbox import retry_delay
from app.worker.tasks import account_cleanup, push_calendars
from app.worker.tasks import dispatch_summaries_for_tz as dispatch
from app.worker.tasks.calendar_deletes import drain

_U, _U2 = "usr_outbox", "usr_outbox_2"


@pytest.fixture
async def factory():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)

    async def clean():
        async with f.begin() as s:
            await s.execute(text("DELETE FROM users WHERE id IN (:a, :b)"), {"a": _U, "b": _U2})

    await clean()
    async with f.begin() as s:
        for uid in (_U, _U2):
            await s.execute(
                text(
                    "INSERT INTO users (id, email, created_at, country, timezone)"
                    " VALUES (:id, :email, now(), 'KR', 'Asia/Seoul')"
                ),
                {"id": uid, "email": f"{uid}@example.invalid"},
            )
    yield f
    await clean()
    await engine.dispose()


async def _connect(f, *, needs_reauth=False) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO google_calendar_connections (id, user_id, google_user_id,"
                " access_token, refresh_token, token_expires_at, scope, needs_reauth, created_at)"
                " VALUES ('gcc_outbox', :u, 'g', 'tok', 'r', now() + interval '30 days', 's',"
                " :n, now())"
            ),
            {"u": _U, "n": needs_reauth},
        )


async def _todo(s, tid="todo_ob", gid="gcal_1", status="synced", origin=None) -> None:
    await s.execute(
        text(
            "INSERT INTO todos (id, user_id, title, status, date_key, tags, google_event_id,"
            " calendar_push_status, external_origin, created_at)"
            " VALUES (:id, :u, '할 일', 'not-start', '2026-12-29', '{}', :g, :st, :o, now())"
        ),
        {"id": tid, "u": _U, "g": gid, "st": status, "o": origin},
    )


async def _delete(s, tid="todo_ob", scope="this") -> None:
    outcome = await DeleteTodoUseCase(TodoRepository(s)).execute(tid, _U, scope)
    assert outcome.delete_google_event_id
    await CalendarDeleteOutboxRepository(s).add(_U, outcome.delete_google_event_id)


class _NoAutoPush:
    async def find_by_user_id(self, user_id):
        return SimpleNamespace(calendar_auto_push_todo=False, calendar_auto_delete_todo=True)


def _trash(s) -> TodoTrashUseCase:
    return TodoTrashUseCase(
        TodoRepository(s),
        _NoAutoPush(),  # type: ignore[arg-type]
        CalendarRepository(s),
        TodoEmbeddingRepository(s),
        CalendarDeleteOutboxRepository(s),
    )


class _Google:
    def __init__(self, fail=False) -> None:
        self.fail = fail
        self.deleted: list[str] = []
        self.tried = 0

    async def delete_event(self, token, gid):
        self.tried += 1
        if self.fail:
            raise CalendarApiUnavailableException("503")
        self.deleted.append(gid)


async def _rows(f, table="calendar_delete_outbox") -> list:
    async with f.begin() as s:
        return list(
            (
                await s.execute(
                    text(f"SELECT * FROM {table} WHERE user_id = :u ORDER BY id"), {"u": _U}
                )
            ).mappings()
        )


def _now() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=1)


# ── Google 일정 삭제 ─────────────────────────────────────────────────────────


async def test_rolled_back_delete_never_reaches_google(factory):
    await _connect(factory)
    async with factory.begin() as s:
        await _todo(s)
    with pytest.raises(RuntimeError):
        async with factory.begin() as s:
            await _delete(s)
            raise RuntimeError("commit 전에 실패")
    google = _Google()
    await drain(factory, google, _now())
    assert google.tried == 0
    async with factory.begin() as s:
        assert await TodoRepository(s).find_by_id("todo_ob", _U) is not None


async def test_committed_delete_runs_once_and_failure_is_retried_then_given_up(factory):
    await _connect(factory)
    async with factory.begin() as s:
        await _todo(s)
        await _delete(s)
    now, down = _now(), _Google(fail=True)
    await drain(factory, down, now)
    [row] = await _rows(factory)
    assert row["attempts"] == 1 and row["next_attempt_at"] == now + timedelta(minutes=1)
    await drain(factory, down, now + timedelta(seconds=30))  # 아직 때가 아니다
    assert down.tried == 1

    google = _Google()
    await drain(factory, google, now + timedelta(minutes=1))
    await drain(factory, google, now + timedelta(minutes=2))
    assert google.deleted == ["gcal_1"] and await _rows(factory) == []

    async with factory.begin() as s:
        await CalendarDeleteOutboxRepository(s).add(_U, "gcal_forever")
    await drain(factory, down, _now() + timedelta(hours=24))
    assert await _rows(factory) == []


async def test_unexpected_error_backs_off_and_does_not_block_other_rows(factory):
    await _connect(factory)
    async with factory.begin() as s:
        for gid in ("gcal_a", "gcal_b"):
            await CalendarDeleteOutboxRepository(s).add(_U, gid)

    class _Buggy(_Google):
        async def delete_event(self, token, gid):
            if gid == "gcal_a":
                raise ValueError("bug")
            await super().delete_event(token, gid)

    google = _Buggy()
    await drain(factory, google, _now())
    assert google.deleted == ["gcal_b"]
    assert [(r["google_event_id"], r["attempts"]) for r in await _rows(factory)] == [("gcal_a", 1)]


async def test_reauth_needed_waits_but_disconnected_is_dropped(factory):
    async with factory.begin() as s:
        await CalendarDeleteOutboxRepository(s).add(_U, "gcal_1")
    await _connect(factory, needs_reauth=True)
    google = _Google()
    await drain(factory, google, _now())
    assert len(await _rows(factory)) == 1  # 다시 연결하면 지운다

    async with factory.begin() as s:
        await s.execute(
            text("DELETE FROM google_calendar_connections WHERE user_id = :u"), {"u": _U}
        )
    await drain(factory, google, _now() + timedelta(hours=1))
    assert await _rows(factory) == [] and google.tried == 0


def test_retry_delay_grows_to_an_hour():
    minutes = [retry_delay(n) // timedelta(minutes=1) for n in (1, 2, 3, 6, 7, 500)]
    assert minutes == [1, 2, 4, 32, 60, 60]


# ── 되살리기 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("origin", "status", "push"),
    [
        (None, "pending", True),
        ("ai_tainted", "pending", True),  # AI 가 만든 할 일은 앱이 원본이다
        ("google_invite", "synced", False),
    ],
)
async def test_restore_before_the_delete_keeps_the_event(factory, origin, status, push):
    """삭제가 돌기 전에 되살리면 일정이 살아 있어야 한다. 가져온 일정은 다시 보내지 않는다."""
    await _connect(factory)
    async with factory.begin() as s:
        await _todo(s, origin=origin)
        await _delete(s)
    async with factory.begin() as s:
        restored = await _trash(s).restore(_U, "todo_ob")
    assert restored is not None and restored.push is push
    google = _Google()
    await drain(factory, google, _now())
    assert google.tried == 0
    async with factory.begin() as s:
        todo = await TodoRepository(s).find_by_id("todo_ob", _U)
    assert (todo.google_event_id, todo.calendar_push_status) == ("gcal_1", status)


async def test_restore_after_the_delete_clears_the_link(factory):
    await _connect(factory)
    async with factory.begin() as s:
        await _todo(s)
        await _delete(s)
    await drain(factory, _Google(), _now())
    async with factory.begin() as s:
        restored = await _trash(s).restore(_U, "todo_ob")
        todo = await TodoRepository(s).find_by_id("todo_ob", _U)
    assert restored is not None and not restored.push  # 자동 보내기 꺼짐
    assert todo.google_event_id is None and todo.calendar_push_status is None


async def test_restore_during_the_delete_waits_and_sees_it_was_deleted(factory):
    await _connect(factory)
    async with factory.begin() as s:
        await _todo(s)
        await _delete(s)
    calling, answer = asyncio.Event(), asyncio.Event()

    class _Slow(_Google):
        async def delete_event(self, token, gid):
            calling.set()
            await answer.wait()
            await super().delete_event(token, gid)

    async def restore():
        async with factory.begin() as s:
            await _trash(s).restore(_U, "todo_ob")

    draining = asyncio.create_task(drain(factory, _Slow(), _now()))
    await calling.wait()
    restoring = asyncio.create_task(restore())
    await asyncio.sleep(0.2)
    waited = not restoring.done()
    answer.set()  # 확인에 실패해도 행 잠금이 남지 않게 먼저 풀고 비교한다
    await asyncio.gather(draining, restoring)
    assert waited  # Google 응답을 기다린다
    async with factory.begin() as s:
        todo = await TodoRepository(s).find_by_id("todo_ob", _U)
    assert todo is not None and todo.google_event_id is None  # 지워진 일정을 가리키지 않는다


@pytest.mark.parametrize("unlinking", [True, False])
async def test_restore_does_not_relink_what_was_not_linked(factory, unlinking):
    """연동을 푸는 중이었거나 연결이 끊긴 뒤 남은 일정 id 는 되살려도 다시 이어 붙이지 않는다."""
    async with factory.begin() as s:
        await _todo(s, status="synced" if unlinking else None)
        if unlinking:
            await TodoRepository(s).mark_for_delete("todo_ob", _U)
        await _delete(s)
    async with factory.begin() as s:
        restored = await _trash(s).restore(_U, "todo_ob")
        todo = await TodoRepository(s).find_by_id("todo_ob", _U)
    assert restored is not None and not restored.push
    assert (todo.google_event_id, todo.calendar_push_status, todo.push_intent) == (None, None, None)
    assert len(await _rows(factory, "calendar_delete_outbox")) == 1  # Google 일정은 예정대로 지운다


async def test_push_does_not_adopt_an_event_waiting_to_be_deleted(factory):
    """연동을 풀고 지운 할 일을 되살려 다시 보낼 때, 곧 지울 옛 일정을 이어 붙이지 않는다."""
    await _connect(factory)
    async with factory.begin() as s:
        await _todo(s)
        await TodoRepository(s).mark_for_delete("todo_ob", _U)
        await _delete(s)
        await _trash(s).restore(_U, "todo_ob")
        await TodoRepository(s).mark_for_push("todo_ob", _U)
        claimed = await TodoRepository(s).claim_single_pending_push("todo_ob", _U, "att")
    events = {"gcal_1"}

    class _Api:
        async def find_event_id_by_archive_todo_id(self, token, todo_id, deleting):
            return min(events - deleting, default=None)

        async def create_event(self, token, ev):
            events.add("gcal_new")
            return "gcal_new"

        async def delete_event(self, token, gid):
            events.discard(gid)

    class _Redis:
        async def publish(self, *a):
            pass

    await push_calendars._process_claimed(
        factory, _Api(), _Redis(), _U, [claimed], "tok"  # type: ignore[arg-type]
    )
    await drain(factory, _Api(), _now())  # type: ignore[arg-type]
    async with factory.begin() as s:
        todo = await TodoRepository(s).find_by_id("todo_ob", _U)
    assert events == {"gcal_new"} and todo.google_event_id == "gcal_new"


async def test_event_lookup_skips_events_waiting_to_be_deleted():
    """지울 원본의 회차도 건너뛰고, 재시도 때는 방금 만든 일정을 찾아 또 만들지 않는다."""
    items = [
        {"id": "gcal_old_20261201T000000Z", "recurringEventId": "gcal_old"},
        {"id": "gcal_old"},
        {"id": "gcal_new_20261201T000000Z", "recurringEventId": "gcal_new"},  # 고친 회차보다 원본
        {"id": "gcal_new"},
    ]
    api = GoogleCalendarApiClient(SimpleNamespace())  # type: ignore[arg-type]
    await api.close()

    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.params["singleEvents"] == "false"
        return httpx.Response(200, json={"items": items})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as api._client:
        assert await api.find_event_id_by_archive_todo_id("t", "x", {"gcal_old"}) == "gcal_new"
        del items[2:]
        assert await api.find_event_id_by_archive_todo_id("t", "x", {"gcal_old"}) is None


async def test_api_and_ai_deletes_write_the_outbox(factory):
    class _Emb:
        async def delete_by_todo(self, todo_id):
            pass

    async with factory.begin() as s:
        await _todo(s, "todo_ob", "gcal_1")
        await _todo(s, "todo_ob2", "gcal_2")
        await _todo(s, "todo_ob3", None, "syncing")  # 일정 id 를 아직 모른다
        await _todo(s, "todo_ob4", None, "failed")
        await _todo(s, "todo_ob5", None, None)  # 연동한 적 없다
        delete, outbox = DeleteTodoUseCase(TodoRepository(s)), CalendarDeleteOutboxRepository(s)
        await delete_todo("todo_ob", delete, outbox, _Emb(), UserContext(_U, ""), "this")
        adapter = TodoAdapter(
            None, None, None, None, delete, _Emb(), None, None, outbox  # type: ignore[arg-type]
        )
        await adapter.delete(_U, "todo_ob2")
        for tid in ("todo_ob3", "todo_ob5"):
            await delete_todo(tid, delete, outbox, _Emb(), UserContext(_U, ""), "this")
        await adapter.delete(_U, "todo_ob4")
        assert await outbox.pending_event_ids(_U) == {"gcal_1", "gcal_2"}
        assert await outbox.pending_todo_ids(_U) == {"todo_ob3", "todo_ob4"}


async def _series(s) -> None:
    """Google 에 올라간 매일 반복 — 옮긴 회차(올라감)와 취소한 회차."""
    await s.execute(
        text(
            "INSERT INTO todos (id, user_id, title, status, date_key, tags, recurrence_rule,"
            " start_time, timezone, google_event_id, calendar_push_status, created_at)"
            " VALUES ('todo_ob_s', :u, '반복', 'not-start', '2026-12-01', '{}',"
            " CAST('{\"unit\": \"day\", \"interval\": 1}' AS jsonb), '2026-12-01T00:00Z',"
            " 'Asia/Seoul', 'gcal_s', 'synced', now())"
        ),
        {"u": _U},
    )
    for tid, status, day, gid in (
        ("todo_ob_moved", "not-start", "2026-12-02", "gcal_s_20261202T000000Z"),
        ("todo_ob_gone", "cancelled", "2026-12-03", None),
    ):
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, tags, series_id,"
                " original_date_key, original_start_time, start_time, timezone,"
                " master_google_event_id, google_event_id, calendar_push_status, created_at)"
                " VALUES (:id, :u, '반복', :st, :d, '{}', 'todo_ob_s', :d,"
                " :at, :at,"
                " 'Asia/Seoul', 'gcal_s', :g, 'synced', now())"
            ),
            {
                "id": tid, "u": _U, "st": status, "d": day, "g": gid,
                "at": datetime.fromisoformat(f"{day}T00:00:00Z"),
            },
        )


async def test_series_restored_before_the_delete_keeps_every_occurrence(factory):
    async with factory.begin() as s:
        await _series(s)
        await _delete(s, "todo_ob_s", "all")
    async with factory.begin() as s:
        await _trash(s).restore(_U, "todo_ob_s")
        repo = TodoRepository(s)
        ids = ("todo_ob_s", "todo_ob_moved", "todo_ob_gone")
        got = {i: await repo.find_by_id(i, _U) for i in ids}
    assert {i: (t.calendar_push_status, t.push_intent) for i, t in got.items()} == {
        "todo_ob_s": ("pending", "push"),
        "todo_ob_moved": ("pending", "push"),
        "todo_ob_gone": (None, None),  # 취소한 회차를 되살려 보내지 않는다
    }
    assert got["todo_ob_moved"].master_google_event_id == "gcal_s"


async def test_cancelling_an_occurrence_drops_its_unfinished_push(factory):
    """보내기가 남은 회차를 취소하면, 그 보내기가 삭제를 취소하고 회차를 되살리지 않는다."""
    async with factory.begin() as s:
        await _series(s)
        repo = TodoRepository(s)
        await repo.mark_for_push("todo_ob_moved", _U)
        claimed = await repo.claim_pending_pushes(_U, "att", 5, _now(), 10)
        assert [t.id for t in claimed] == ["todo_ob_moved"]
        # 화면이 오래돼 가상 회차 id 로 지운 경우
        await DeleteTodoUseCase(repo).execute("todo_ob_s::2026-12-02", _U, "this")
        assert not await repo.heartbeat_push("todo_ob_moved", _U, "att")
        assert await repo.claim_pending_pushes(_U, "att2", 5, _now(), 10) == []


async def test_editing_a_deleted_occurrence_again_cancels_its_delete(factory):
    """지운 회차를 1분 안에 다시 고치면, 뒤늦은 삭제가 방금 보낸 회차를 지우지 않는다."""
    async with factory.begin() as s:
        await _series(s)
        await CalendarDeleteOutboxRepository(s).add(_U, "gcal_s_20261202T000000Z")
        await CalendarDeleteOutboxRepository(s).add(_U, "gcal_other")
        await TodoRepository(s).mark_for_push("todo_ob_moved", _U)
    async with factory.begin() as s:
        claimed = await TodoRepository(s).claim_single_pending_push("todo_ob_moved", _U, "att")

    class _Api:
        async def patch_instance(self, token, instance_id, ev):
            return instance_id

    class _Redis:
        async def publish(self, *a):
            pass

    await push_calendars._process_claimed(
        factory, _Api(), _Redis(), _U, [claimed], "tok"  # type: ignore[arg-type]
    )
    assert [r["google_event_id"] for r in await _rows(factory)] == ["gcal_other"]


# ── 동기화가 지우는 중인 일정을 다시 가져오지 않는다 ─────────────────────────


@pytest.mark.parametrize("known_event", [True, False])
async def test_sync_does_not_reimport_an_event_waiting_to_be_deleted(factory, known_event):
    """지우고 휴지통까지 비우면 가리키는 할 일이 없어 Google 원본처럼 보인다."""
    await _connect(factory)
    async with factory.begin() as s:
        if known_event:
            await _todo(s)
            await _delete(s)
        else:
            await _todo(s, gid=None, status="syncing")
            await TodoRepository(s).soft_delete("todo_ob", _U)
            await CalendarDeleteOutboxRepository(s).add_by_todo(_U, "todo_ob")
        await _trash(s).purge(_U, "todo_ob")

    def raw(gid: str) -> RawCalendarEvent:
        start = datetime(2026, 12, 29, 1, 0, tzinfo=UTC)
        return RawCalendarEvent(  # type: ignore[call-arg]
            google_event_id=gid, calendar_id="primary", title=gid, description=None,
            location=None, start_at=start, end_at=start, all_day=False, date_key="2026-12-29",
            timezone="Asia/Seoul", status="confirmed", html_link=None, organizer_self=True,
            archive_todo_id="todo_ob" if gid == "gcal_1" else None,
        )

    class _Api:
        async def list_events(self, *a, **kw):
            return CalendarEventsPage([raw("gcal_1"), raw("gcal_new")], "next")

    config = SimpleNamespace(
        calendar_sync_staleness_seconds=0,
        calendar_initial_window_days=30,
        calendar_future_window_days=30,
    )
    async with factory.begin() as s:
        await SyncCalendarEventsUseCase(
            GoogleCalendarConnectionRepository(s),
            CalendarEventRepository(s),
            _Api(),  # type: ignore[arg-type]
            config,  # type: ignore[arg-type]
            TodoRepository(s),
            _NoAutoPush(),  # type: ignore[arg-type]
            calendar_deletes=CalendarDeleteOutboxRepository(s),
        ).execute(_U, force=True)
        got = await TodoRepository(s).find_by_google_event_ids(_U, ["gcal_1", "gcal_new"])
    assert [t.google_event_id for t in got] == ["gcal_new"]


# ── 외부 토큰 철회 ───────────────────────────────────────────────────────────


async def test_token_revocation_retries_and_never_logs_the_token(factory):
    async with factory.begin() as s:
        repo = TokenRevocationRepository(s)
        await repo.add(_U, "google", "g_1", "secret-google")
        await repo.add(_U, "github", "gh_1", "secret-github")
    github_up = False

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200)
        if not github_up:
            raise httpx.ConnectError(f"boom {request.content!r}")
        return httpx.Response(204)

    now = _now()
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        with structlog.testing.capture_logs() as logs:
            await account_cleanup.drain_revocations(factory, client, now)
        assert [r["provider"] for r in await _rows(factory, "token_revocation_outbox")] == [
            "github"
        ]
        assert logs and "secret" not in str(logs)
        github_up = True
        await account_cleanup.drain_revocations(factory, client, now + timedelta(minutes=1))
        assert await _rows(factory, "token_revocation_outbox") == []

        # 24시간이 지나도 안 되면 토큰을 지운다 — DB 에 남겨 두지 않는다
        github_up = False
        async with factory.begin() as s:
            await TokenRevocationRepository(s).add(_U, "github", "gh_1", "secret-github")
        await account_cleanup.drain_revocations(factory, client, _now() + timedelta(hours=24))
        assert await _rows(factory, "token_revocation_outbox") == []


async def test_reconnected_provider_account_is_not_revoked(factory):
    """철회는 외부 계정의 앱 권한 전체를 끊는다 — 다시 가입해 연결한 계정의 것이면 하지 않는다."""
    async with factory.begin() as s:
        repo = TokenRevocationRepository(s)
        await repo.add(_U, "github", "gh_back", "t1")
        await repo.add(_U, "google", "g_back", "t2")
        await repo.add(_U, "github", "g_back", "t3")  # 다른 서비스의 같은 번호 — 철회한다
        await s.execute(
            text(
                "INSERT INTO oauth_connections (id, user_id, provider, provider_user_id,"
                " access_token, created_at) VALUES ('oc_ob', :u, 'github', 'gh_back', 'n', now())"
            ),
            {"u": _U2},
        )
        await s.execute(
            text(
                "INSERT INTO google_calendar_connections (id, user_id, google_user_id,"
                " access_token, refresh_token, token_expires_at, scope, needs_reauth, created_at)"
                " VALUES ('gcc_back', :u, 'g_back', 'a', 'r', now(), 's', false, now())"
            ),
            {"u": _U2},
        )
    revoked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        revoked.append(request.content.decode())
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        await account_cleanup.drain_revocations(factory, client, _now())
    assert len(revoked) == 1 and "t3" in revoked[0]
    assert await _rows(factory, "token_revocation_outbox") == []


# ── 처음 보내는 사이 지우거나 고친 할 일 ──────────────────────────────────────


class _LiveGoogle:
    """일정을 만드는 도중에 `during` 을 끼워 넣고, `lost` 면 만들고도 응답을 잃는다."""

    def __init__(self, *, during=None, lost=False) -> None:
        self.events: set[str] = set()
        self.titles: dict[str, str] = {}
        self.during, self.lost, self.down, self.created = during, lost, False, 0

    async def find_event_id_by_archive_todo_id(self, token, todo_id, deleting=frozenset()):
        return min(self.events - set(deleting), default=None)

    async def create_event(self, token, ev):
        self.created += 1
        gid = f"g{self.created}"
        self.events.add(gid)
        self.titles[gid] = ev.title
        during, self.during = self.during, None
        if during is not None:
            await during()
        if self.lost:
            raise CalendarApiUnavailableException("timeout")
        return gid

    async def update_event(self, token, gid, ev):
        if gid not in self.events:
            return None
        self.titles[gid] = ev.title
        return gid

    async def delete_event(self, token, gid):
        if self.down:
            raise CalendarApiUnavailableException("503")
        self.events.discard(gid)


class _Redis:
    async def publish(self, *a):
        pass


async def _push(f, api, attempt="att") -> None:
    async with f.begin() as s:
        claimed = await TodoRepository(s).claim_single_pending_push("todo_ob", _U, attempt)
    assert claimed is not None
    await push_calendars._process_claimed(f, api, _Redis(), _U, [claimed], "tok")


async def _delete_like_the_api(f) -> None:
    async with f.begin() as s:
        await delete_todo(
            "todo_ob",
            DeleteTodoUseCase(TodoRepository(s)),
            CalendarDeleteOutboxRepository(s),
            TodoEmbeddingRepository(s),
            UserContext(_U, ""),
            "this",
        )


async def _unlink(f) -> None:
    async with f.begin() as s:
        await TodoRepository(s).mark_for_delete("todo_ob", _U)


async def _first_push(f) -> None:
    await _connect(f)
    async with f.begin() as s:
        await _todo(s, gid=None, status="pending")


async def _link(f) -> tuple:
    async with f.begin() as s:
        row = await s.execute(
            text("SELECT calendar_push_status, google_event_id FROM todos WHERE id = 'todo_ob'")
        )
        return tuple(row.one())


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer_lost"])
async def test_todo_deleted_during_its_first_push_leaves_no_event(factory, lost):
    await _first_push(factory)
    api = _LiveGoogle(during=lambda: _delete_like_the_api(factory), lost=lost)
    await _push(factory, api)
    assert api.events == {"g1"}
    api.down = True  # Google 장애 — 적어 둔 것이 남아 다시 한다
    await drain(factory, api, _now() + timedelta(minutes=3))
    assert api.events == {"g1"} and await _rows(factory)
    api.down = False
    await drain(factory, api, _now() + timedelta(minutes=30))
    assert api.events == set() and await _rows(factory) == []


async def test_event_lookup_waits_for_an_unanswered_create(factory):
    """지운 직후에는 일정이 아직 안 보일 수 있다 — 바로 찾고 '없다' 로 끝내지 않는다."""
    await _first_push(factory)
    await _delete_like_the_api(factory)
    await drain(factory, _LiveGoogle(), _now())
    assert len(await _rows(factory)) == 1


async def test_unlinking_during_the_first_push_leaves_no_event(factory):
    await _first_push(factory)
    api = _LiveGoogle(during=lambda: _unlink(factory), lost=True)
    await _push(factory, api)
    await _push(factory, api, "att2")  # 연동 해제 반영 — 일정 id 를 모른다
    assert await _link(factory) == (None, None)
    await drain(factory, api, _now() + timedelta(minutes=3))
    assert api.events == set()


async def test_relinked_todo_keeps_the_event_waiting_to_be_looked_up(factory):
    await _first_push(factory)
    api = _LiveGoogle(during=lambda: _unlink(factory), lost=True)
    await _push(factory, api)
    await _push(factory, api, "att2")
    async with factory.begin() as s:
        await TodoRepository(s).mark_for_push("todo_ob", _U)
    await _push(factory, api, "att3")
    await drain(factory, api, _now() + timedelta(minutes=3))
    assert await _link(factory) == ("synced", "g1") and api.events == {"g1"}


async def test_restored_before_its_event_is_looked_up_adopts_it(factory):
    await _first_push(factory)
    api = _LiveGoogle(during=lambda: _delete_like_the_api(factory), lost=True)
    await _push(factory, api)
    async with factory.begin() as s:
        restored = await _trash(s).restore(_U, "todo_ob")
    assert restored is not None and restored.push and await _rows(factory) == []
    await _push(factory, api, "att2")
    await drain(factory, api, _now() + timedelta(minutes=3))
    assert await _link(factory) == ("synced", "g1") and api.events == {"g1"}


@pytest.mark.parametrize("late", [False, True], ids=["adopted_first", "cleaned_first"])
async def test_edit_during_the_first_push_keeps_the_adopted_event(factory, late):
    """고친 뒤의 push 가 앞선 push 의 일정을 이어 붙였으면, 앞선 push 가 그것을 지우지 않는다."""
    await _first_push(factory)

    async def edit() -> None:
        async with factory.begin() as s:
            await s.execute(text("UPDATE todos SET title = '새 제목' WHERE id = 'todo_ob'"))
            await TodoRepository(s).mark_for_push("todo_ob", _U)
        if not late:
            await _push(factory, api, "att2")

    api = _LiveGoogle(during=edit)
    if late:  # 앞선 push 가 먼저 삭제를 적는다 — 다음 push 는 이미 그 일정을 찾아 둔 상태
        await _push(factory, api)
        await drain(factory, api, _now())  # 확정하기 전에 매분 작업이 돌아도 지우지 않는다
        assert len(await _rows(factory)) == 1 and api.events == {"g1"}
        async with factory.begin() as s:
            claimed = await TodoRepository(s).claim_single_pending_push("todo_ob", _U, "att2")
        await push_calendars._finalize(
            factory, _Redis(), _U, claimed, "att2", PushOutcome("push_success", result_gid="g1")
        )
    else:
        await _push(factory, api)
        assert api.titles == {"g1": "새 제목"}  # 이어 붙인 일정도 고친 내용으로
    await drain(factory, api, _now() + timedelta(minutes=3))
    assert await _link(factory) == ("synced", "g1") and api.events == {"g1"}


async def test_edit_during_the_first_push_removes_the_duplicate(factory):
    await _first_push(factory)

    async def edit() -> None:
        async with factory.begin() as s:
            await TodoRepository(s).mark_for_push("todo_ob", _U)

    api = _LiveGoogle(during=edit)
    await _push(factory, api)
    await _push(factory, api, "att2")
    await drain(factory, api, _now() + timedelta(minutes=3))
    assert await _link(factory) == ("synced", "g2") and api.events == {"g2"}


async def test_account_reconnected_while_earlier_rows_run_is_not_revoked(factory):
    async with factory.begin() as s:
        repo = TokenRevocationRepository(s)
        await repo.add(_U, "github", "gh_first", "t1")
        await repo.add(_U, "google", "g_back", "t2")
        await s.execute(
            text(
                "UPDATE token_revocation_outbox SET next_attempt_at = now() - interval '1 hour'"
                " WHERE provider_user_id = 'gh_first'"
            )
        )
    asked: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        async with factory.begin() as s:  # 첫 줄을 철회하는 사이 같은 Google 계정으로 다시 가입
            await s.execute(
                text(
                    "INSERT INTO oauth_connections (id, user_id, provider, provider_user_id,"
                    " access_token, created_at)"
                    " VALUES ('oc_ob2', :u, 'google', 'g_back', 'n', now())"
                ),
                {"u": _U2},
            )
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        await account_cleanup.drain_revocations(factory, client, _now())
    assert asked == ["api.github.com"]
    assert await _rows(factory, "token_revocation_outbox") == []


# ── 사라진 자동 요약 ─────────────────────────────────────────────────────────


async def test_stale_pending_summaries_are_resent_in_order(factory, monkeypatch):
    async with factory.begin() as s:
        for sid, user, kind, start, status, age in (
            ("summ_ob_m", _U, "monthly", "2026-11-01", "pending", "5 hours"),
            ("summ_ob_w2", _U, "weekly", "2026-11-09", "pending", "5 hours"),
            ("summ_ob_w1", _U, "weekly", "2026-11-02", "in_progress", "5 hours"),  # 워커가 죽음
            ("summ_ob_run", _U, "weekly", "2026-11-23", "in_progress", "1 hour"),  # 만드는 중
            ("summ_ob_new", _U, "weekly", "2026-11-16", "pending", "1 hour"),  # 아직 기다리는 중
            ("summ_ob_old", _U, "weekly", "2026-10-05", "pending", "30 hours"),  # 포기
            ("summ_ob_done", _U, "weekly", "2026-10-12", "completed", "5 hours"),
            ("summ_ob_gone", _U2, "weekly", "2026-11-02", "pending", "5 hours"),  # 지운 계정
        ):
            await s.execute(
                text(
                    "INSERT INTO retro_summaries (id, user_id, summary_type, period_start,"
                    " period_end, status, is_empty, created_at) VALUES (:id, :u, :k,"
                    " :d, :d, :st, false,"
                    f" now() - interval '{age}')"
                ),
                {"id": sid, "u": user, "k": kind, "d": date.fromisoformat(start), "st": status},
            )
        await s.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": _U2})

    sent: list[tuple] = []

    def apply_async(self, **_):
        assert self.options["expires"] < 3600  # 매시간 쌓이지 않는다
        sent.append((self.args[0], self.kwargs["send_notification"]))
        if self.args[0] == "summ_ob_w1":
            raise dispatch.BrokerError("down")  # 하나를 못 보내도 나머지는 보낸다

    monkeypatch.setattr(dispatch.Signature, "apply_async", apply_async)
    await dispatch._resend_stale_pending(factory, datetime.now(UTC))
    # 주간부터, 알림은 마지막 하나만. 멈춘 '만드는 중' 은 다시 시작할 수 있게 되돌린다.
    assert sent == [("summ_ob_w1", False), ("summ_ob_w2", False), ("summ_ob_m", True)]
    async with factory.begin() as s:
        rows = await s.execute(text("SELECT id, status FROM retro_summaries"))
        status = dict(rows.tuples().all())
    assert status["summ_ob_w1"] == "pending" and status["summ_ob_run"] == "in_progress"
    assert status["summ_ob_done"] == "completed"


async def test_one_users_failure_does_not_stop_the_next(factory, monkeypatch):
    async with factory.begin() as s:
        for uid in (_U, _U2):
            await s.execute(
                text(
                    "INSERT INTO user_settings (user_id, auto_summary_weekly)"
                    " VALUES (:u, true)"
                ),
                {"u": uid},
            )
    seen: list[str] = []

    async def build(repo, user_id, *a):
        seen.append(user_id)
        if len(seen) == 1:
            raise RuntimeError("이 사용자만 실패")
        return []

    async def resend(*a):
        seen.append("resend")

    monkeypatch.setattr(
        dispatch, "TRIGGER_HOUR", datetime.now(ZoneInfo("Asia/Seoul")).hour
    )
    monkeypatch.setattr(dispatch, "_due_types", lambda *a: [SummaryType.WEEKLY])
    monkeypatch.setattr(dispatch, "_build_tasks_for_user", build)
    monkeypatch.setattr(dispatch, "_resend_stale_pending", resend)
    monkeypatch.setattr(dispatch, "get_worker_session_factory", lambda: factory)
    await dispatch.dispatch_summaries_for_tz_task.run()
    assert {_U, _U2} <= set(seen) and seen[-1] == "resend"

