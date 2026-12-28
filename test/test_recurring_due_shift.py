"""반복 회차의 마감일은 base 의 "할 날짜~마감 간격"을 회차 날짜에 맞춰 옮긴 값이다.

그대로 복사하면 뒤 회차의 마감이 할 날짜보다 앞서 처음부터 지난 일로 보인다.
"""

from datetime import UTC, datetime

import pytest
from test_calendar_import_google_series import _KST, _cancelled_instance, _instance, _Todos
from test_update_todo_following_scope import FakeTodoRepo, _master, _materialized_exception

from app.google_calendar.application.use_cases.sync_calendar_events import (
    SyncCalendarEventsUseCase,
)
from app.todo.application.dtos.commands import UpdateTodoCommand
from app.todo.application.use_cases.update_todo import UpdateTodoUseCase
from app.todo.domain.models.todo import Todo
from app.todo.domain.utils.recurrence import compute_instance_due, make_virtual


def _due_master() -> Todo:
    master = _master()  # 2026-08-01 부터 매일
    master.due_date_key = "2026-08-03"
    return master


async def _update(repo: FakeTodoRepo, id: str, scope: str, **patch: object) -> Todo:
    cmd = UpdateTodoCommand(id=id, user_id="user_1", recurrence_scope=scope, **patch)  # type: ignore[arg-type]
    return (await UpdateTodoUseCase(repo).execute(cmd)).todo  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("due", "slot", "expected"),
    [
        ("2026-08-03", "2026-08-01", "2026-08-03"),
        ("2026-08-03", "2026-08-30", "2026-09-01"),
        ("2026-08-01", "2026-12-31", "2026-12-31"),
        ("2026-08-03", "2028-02-27", "2028-02-29"),
        (None, "2026-08-30", None),
    ],
)
def test_compute_instance_due(due: str | None, slot: str, expected: str | None) -> None:
    assert compute_instance_due(due, "2026-08-01", slot) == expected


def test_virtual_instances_keep_the_gap() -> None:
    master = _due_master()
    assert make_virtual(master, "2026-08-01").due_date_key == "2026-08-03"
    assert make_virtual(master, "2026-08-10").due_date_key == "2026-08-12"


async def test_this_scope_materializes_with_shifted_due() -> None:
    repo = FakeTodoRepo([_due_master()])
    exc = await _update(repo, "todo_master::2026-08-10", "this", title="하나만")
    assert (exc.date_key, exc.due_date_key) == ("2026-08-10", "2026-08-12")


async def test_explicit_due_wins_over_shift() -> None:
    repo = FakeTodoRepo([_due_master()])
    exc = await _update(repo, "todo_master::2026-08-10", "this", due_date_key="2026-08-20")
    assert exc.due_date_key == "2026-08-20"
    cleared = await _update(repo, "todo_master::2026-08-11", "this", due_date_key=None)
    assert cleared.due_date_key is None


async def test_following_split_from_virtual_shifts_due() -> None:
    repo = FakeTodoRepo([_due_master()])
    base = await _update(repo, "todo_master::2026-08-10", "following", title="v2")
    assert (base.date_key, base.due_date_key) == ("2026-08-10", "2026-08-12")
    assert make_virtual(base, "2026-08-11").due_date_key == "2026-08-13"


async def test_following_split_from_exception_uses_its_own_gap() -> None:
    master = _due_master()
    exc = _materialized_exception(master, "2026-08-10")
    exc.date_key = "2026-08-11"  # 하루 옮기고 마감은 따로 정한 회차 (간격 5일)
    exc.due_date_key = "2026-08-16"
    base = await _update(FakeTodoRepo([master, exc]), exc.id, "following", title="v2")
    assert (base.date_key, base.due_date_key) == ("2026-08-10", "2026-08-15")


async def test_google_occurrence_import_shifts_due() -> None:
    master = _due_master()
    master.start_time = datetime(2026, 8, 1, 1, 0, tzinfo=UTC)
    master.timezone = "Asia/Seoul"
    todos = _Todos([master])
    use_case = SyncCalendarEventsUseCase.__new__(SyncCalendarEventsUseCase)
    use_case._todo_repo = todos  # type: ignore[assignment]
    now = datetime.now(UTC)
    moved = _instance(
        "g",
        datetime(2026, 8, 10, 10, 0, tzinfo=_KST),
        start=datetime(2026, 8, 12, 10, 0, tzinfo=_KST),
    )
    await use_case._import_occurrence(moved, master, now)
    await use_case._import_occurrence(
        _cancelled_instance("g", datetime(2026, 8, 15, 10, 0, tzinfo=_KST)),
        master,
        now,
        cancelled=True,
    )
    assert [(t.date_key, t.due_date_key) for t in todos.rows[1:]] == [
        ("2026-08-12", "2026-08-14"),
        ("2026-08-15", "2026-08-17"),
    ]


async def test_following_split_from_old_copied_due_uses_master_gap() -> None:
    """예전 예외 row 가 그대로 복사해 둔 base 마감이 새 시리즈로 번지면 안 된다."""
    master = _due_master()
    exc = _materialized_exception(master, "2026-08-10")
    exc.due_date_key = "2026-08-03"
    base = await _update(FakeTodoRepo([master, exc]), exc.id, "following", title="v2")
    assert (base.date_key, base.due_date_key) == ("2026-08-10", "2026-08-12")
