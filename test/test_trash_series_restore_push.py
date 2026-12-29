"""휴지통에서 되살린 반복 시리즈의 Google 반영 — 실제 Postgres 에서.

되살리면 Google 연동 흔적을 비우고 base 만 다시 push 한다. 새로 만든 시리즈 일정의 RRULE 은
모든 회차를 다시 보여 주므로, base push 가 새 gid 로 확정되는 순간(`_finalize`) 예외 row 를
새 gid 에 다시 이어야 한다 — 취소한 회차는 그 instance 를 지우고, 옮긴 회차는 instance PATCH.
같은 gid 로 갱신된 평범한 base push 는 예외 row 를 건드리지 않는다.
"""

import os
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.calendars.infrastructure.persistence.repositories.calendar_repo import CalendarRepository
from app.google_calendar.application.services.calendar_push_service import PushOutcome
from app.todo.application.use_cases.delete_todo import DeleteTodoUseCase
from app.todo.application.use_cases.trash import TodoTrashUseCase
from app.todo.infrastructure.persistence.repositories.calendar_delete_outbox_repo import (
    CalendarDeleteOutboxRepository,
)
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository
from app.topic.infrastructure.persistence.repositories.chunk_repo import TodoEmbeddingRepository
from app.worker.tasks import push_calendars

# 기본값 없음 — 실수로 개발/운영 DB 에 붙지 않게 TEST_DATABASE_URL 이 없으면 건너뛴다.
_TEST_DB_URL = os.environ.get("TEST_DATABASE_URL")
_U = "usr_trash_series_push"
_RULE = '{"unit": "day", "interval": 1}'


class _Settings:
    async def find_by_user_id(self, user_id):
        class S:
            calendar_auto_push_todo = True

        return S()


class _Redis:
    async def publish(self, *a):
        pass


@pytest.fixture
async def factory():
    if not _TEST_DB_URL:
        pytest.skip("TEST_DATABASE_URL 이 없다")
    engine = create_async_engine(_TEST_DB_URL)
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            col = await s.scalar(
                text(
                    "SELECT 1 FROM information_schema.columns"
                    " WHERE table_name='todos' AND column_name='deleted_at'"
                )
            )
        if col is None:
            pytest.skip("TEST_DATABASE_URL 의 DB 가 최신 마이그레이션이 아니다")
    except OSError:
        pytest.skip("test DB unavailable")
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _U})
        await s.execute(
            text(
                "INSERT INTO users (id, email, created_at, country, timezone)"
                " VALUES (:id, 'series-push@example.invalid', now(), 'KR', 'Asia/Seoul')"
            ),
            {"id": _U},
        )
    yield f
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _U})
    await engine.dispose()


@pytest.fixture
def enqueued(monkeypatch):
    calls: list[tuple[str, tuple]] = []
    monkeypatch.setattr(
        push_calendars.push_calendar_event_task, "delay", lambda *a: calls.append(("push", a))
    )
    return calls


async def _seed_linked_series(s) -> None:
    """Google 에 연동된 매일 반복(시간 있음) + 옮긴 회차 + 취소한 회차."""
    start = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)  # KST 09:00
    await s.execute(
        text(
            "INSERT INTO todos (id, user_id, title, status, date_key, tags, recurrence_rule,"
            " start_time, end_time, timezone, google_event_id, calendar_push_status, created_at)"
            " VALUES ('todo_sp_base', :u, '스탠드업', 'not-start', '2026-11-16', '{}',"
            " CAST(:rule AS jsonb), :st, :st, 'Asia/Seoul', 'gcal_old', 'synced', now())"
        ),
        {"u": _U, "rule": _RULE, "st": start},
    )
    for tid, status, day, moved_to in (
        ("todo_sp_moved", "not-start", "2026-11-17", "2026-11-18"),
        ("todo_sp_cancel", "cancelled", "2026-11-19", "2026-11-19"),
    ):
        orig = datetime(2026, 11, int(day[-2:]), 0, 0, tzinfo=UTC)
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, tags, series_id,"
                " original_date_key, original_start_time, start_time, timezone,"
                " master_google_event_id, google_event_id, calendar_push_status, created_at)"
                " VALUES (:id, :u, '스탠드업', :st, :d, '{}', 'todo_sp_base', :od, :ot, :ot,"
                " 'Asia/Seoul', 'gcal_old', :gid, :ps, now())"
            ),
            {
                "id": tid,
                "u": _U,
                "st": status,
                "d": moved_to,
                "od": day,
                "ot": orig,
                "gid": "gcal_old_x" if status != "cancelled" else None,
                "ps": "synced" if status != "cancelled" else None,
            },
        )


async def _claim_and_finalize(f, todo_id: str, outcome_gid: str, newly_created: bool) -> None:
    async with f.begin() as s:
        claimed = await TodoRepository(s).claim_single_pending_push(todo_id, _U, "att_sp")
    assert claimed is not None
    await push_calendars._finalize(
        f,
        _Redis(),  # type: ignore[arg-type]
        _U,
        claimed,
        "att_sp",
        PushOutcome("push_success", result_gid=outcome_gid, newly_created=newly_created),
    )


async def test_restored_series_reapplies_moved_and_cancelled_occurrences(factory, enqueued):
    async with factory.begin() as s:
        await _seed_linked_series(s)
        await DeleteTodoUseCase(TodoRepository(s)).execute("todo_sp_base", _U, "all")
    async with factory.begin() as s:
        trash = TodoTrashUseCase(
            TodoRepository(s),
            _Settings(),
            CalendarRepository(s),
            TodoEmbeddingRepository(s),
            CalendarDeleteOutboxRepository(s),
        )
        restored = await trash.restore(_U, "todo_sp_base")
        assert restored is not None and restored.push

    await _claim_and_finalize(factory, "todo_sp_base", "gcal_new", newly_created=True)

    async with factory.begin() as s:
        repo = TodoRepository(s)
        moved = await repo.find_by_id("todo_sp_moved", _U)
        cancel = await repo.find_by_id("todo_sp_cancel", _U)
    assert moved.master_google_event_id == "gcal_new" and moved.google_event_id is None
    assert moved.calendar_push_status == "pending" and moved.push_intent == "push"
    assert cancel.master_google_event_id == "gcal_new" and cancel.calendar_push_status is None
    # 취소한 회차의 삭제는 다시 잇기와 같은 트랜잭션에서 outbox 에
    async with factory.begin() as s:
        deleting = await CalendarDeleteOutboxRepository(s).pending_event_ids(_U)
    assert deleting == {"gcal_new_20261119T000000Z"}
    assert enqueued == [("push", (_U, "todo_sp_moved"))]


async def test_base_update_with_same_gid_leaves_exceptions_alone(factory, enqueued):
    async with factory.begin() as s:
        await _seed_linked_series(s)
        await TodoRepository(s).mark_for_push("todo_sp_base", _U)

    await _claim_and_finalize(factory, "todo_sp_base", "gcal_old", newly_created=False)

    async with factory.begin() as s:
        moved = await TodoRepository(s).find_by_id("todo_sp_moved", _U)
    assert moved.calendar_push_status == "synced" and moved.google_event_id == "gcal_old_x"
    assert enqueued == []
