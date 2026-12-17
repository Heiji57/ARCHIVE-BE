"""캘린더 가져오기 저장소 쿼리 — 실제 Postgres(TEST_DATABASE_URL).

- `create_from_calendar_event`: 시리즈 base(규칙)·예외 row 칸까지 넣는다. 같은 gid 나 같은
  회차(series_id, original_date_key)가 이미 있으면 None — ARCHIVE 에서 고친 회차를 덮지 않는다.
- `find_owned_ids`: 이 사용자의 할 일 id 만, 휴지통 행도 포함.
"""

from datetime import UTC, datetime

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.todo.domain.models.todo import RecurrenceRule, Todo
from app.todo.domain.models.value_objects import TaskStatus
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository

_A, _B = "usr_calimport_a", "usr_calimport_b"
_NOW = datetime(2026, 12, 17, tzinfo=UTC)


@pytest.fixture
async def factory():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            for uid in (_A, _B):
                await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": uid})
                await s.execute(
                    text(
                        "INSERT INTO users (id, email, created_at, country, timezone)"
                        " VALUES (:id, :email, now(), 'KR', 'Asia/Seoul')"
                    ),
                    {"id": uid, "email": f"{uid}@example.invalid"},
                )
    except OSError:
        pytest.skip("test DB unavailable")
    yield f
    async with f.begin() as s:
        for uid in (_A, _B):
            await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": uid})
    await engine.dispose()


def _todo(tid: str, gid: str, **kw) -> Todo:
    return Todo(
        id=tid,
        user_id=kw.pop("user_id", _A),
        title="대방어 회의",
        status=kw.pop("status", TaskStatus.NOT_START),
        date_key=kw.pop("date_key", "2026-08-24"),
        created_at=_NOW,
        updated_at=_NOW,
        google_event_id=gid,
        external_origin="google",
        **kw,
    )


async def test_series_base_and_exception_rows_round_trip(factory):
    rule = RecurrenceRule(unit="week", interval=1, until="2027-01-25")
    original = datetime(2026, 10, 12, 13, 0, tzinfo=UTC)
    async with factory.begin() as s:
        repo = TodoRepository(s)
        base = await repo.create_from_calendar_event(
            _todo("todo_ci_base", "m1", recurrence_rule=rule)
        )
        exc = await repo.create_from_calendar_event(
            _todo(
                "todo_ci_exc",
                "m1_20261012T130000Z",
                date_key="2026-10-13",
                series_id="todo_ci_base",
                original_date_key="2026-10-12",
                original_start_time=original,
                master_google_event_id="m1",
            )
        )
        # 같은 회차에 다른 gid 로 또 오면(이미 고친 회차) 덮지 않는다.
        again = await repo.create_from_calendar_event(
            _todo(
                "todo_ci_exc2",
                "m1_other",
                status=TaskStatus.CANCELLED,
                date_key="2026-10-12",
                series_id="todo_ci_base",
                original_date_key="2026-10-12",
            )
        )
        dup_gid = await repo.create_from_calendar_event(_todo("todo_ci_dup", "m1"))

    assert base is not None and base.is_series_base and base.recurrence_rule == rule
    assert base.calendar_push_status == "synced"
    assert exc is not None and exc.series_id == "todo_ci_base"
    assert exc.original_start_time == original and exc.master_google_event_id == "m1"
    assert exc.calendar_push_status == "synced" and exc.date_key == "2026-10-13"
    assert again is None and dup_gid is None


async def test_find_owned_ids_includes_trashed_and_excludes_other_users(factory):
    async with factory.begin() as s:
        repo = TodoRepository(s)
        await repo.create_from_calendar_event(_todo("todo_ci_live", "g_live"))
        await repo.create_from_calendar_event(_todo("todo_ci_trash", "g_trash"))
        await repo.create_from_calendar_event(_todo("todo_ci_other", "g_other", user_id=_B))
        await s.execute(
            text("UPDATE todos SET deleted_at = now() WHERE id = 'todo_ci_trash'")
        )

    async with factory.begin() as s:
        owned = await TodoRepository(s).find_owned_ids(
            _A, ["todo_ci_live", "todo_ci_trash", "todo_ci_other", "todo_missing"]
        )
    assert owned == {"todo_ci_live", "todo_ci_trash"}
