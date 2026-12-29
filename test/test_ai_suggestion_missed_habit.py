"""AI 추천 — 놓친 할 일, 놓친 일의 시간 제안, 습관, 묶음 적용·되돌리기.

기준 시각은 KST 2026-11-16(월) 10:00. 일하는 시간은 기본값.
"""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ai_suggestions import _svc

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.application.use_cases.suggestions import (
    ApplySuggestionsBatchUseCase,
    ApplySuggestionUseCase,
    DismissSuggestionUseCase,
    GetSuggestionsUseCase,
    UndoSuggestionsBatchUseCase,
    UndoSuggestionUseCase,
)
from app.ai.domain.exceptions.exceptions import (
    AiSuggestionActionInvalidException,
    AiSuggestionNotFoundException,
    AiSuggestionStaleException,
)
from app.ai.domain.models.learning import BehaviorEvent, BehaviorModel
from app.ai.domain.models.suggestion import Suggestion, SuggestionAction, SuggestionCandidate
from app.ai.domain.services.behavior_model import build_model
from app.ai.domain.services.suggestion_ranker import rank
from app.ai.infrastructure.persistence.repositories.learning_repo import BehaviorRepository
from app.ai.infrastructure.persistence.repositories.suggestion_repo import SuggestionRepository
from app.ai.presentation.requests.requests import ApplySuggestionsBatchRequest
from app.ai.presentation.responses.responses import SuggestionResponse
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository

_USER = "usr_missed_habit"
_SEOUL = ZoneInfo("Asia/Seoul")
_TODAY = date(2026, 11, 16)
_NOW = datetime(2026, 11, 16, 1, 0, tzinfo=UTC)  # KST 10:00 월요일


@pytest.fixture
async def factory():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
        await s.execute(
            text(
                "INSERT INTO users (id, email, created_at, country, timezone)"
                " VALUES (:id, 'mh@example.invalid', now(), 'KR', 'Asia/Seoul')"
            ),
            {"id": _USER},
        )
    yield f
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
    await engine.dispose()


def _day(back: int) -> str:
    return (_TODAY - timedelta(days=back)).isoformat()


def _kst(h: int, m: int = 0, back: int = 0) -> datetime:
    d = _TODAY - timedelta(days=back)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=_SEOUL)


async def _todo(f, todo_id, title, back, *, status="not-start", start=None, minutes=30,
                done_at=None, tags=(), due_back=None, origin=None):
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, due_date_key,"
                " start_time, end_time, timezone, completed_at, created_at, tags,"
                " external_origin) VALUES (:id, :u, :title, :status, :d, :due, :start, :end,"
                " :tz, :done, now(), :tags, :origin)"
            ),
            {
                "id": todo_id, "u": _USER, "title": title, "status": status, "d": _day(back),
                "due": _day(due_back) if due_back is not None else None,
                "start": start, "end": start + timedelta(minutes=minutes) if start else None,
                "tz": "Asia/Seoul" if start else None, "done": done_at,
                "tags": list(tags), "origin": origin,
            },
        )


async def _habit(f, title, backs, *, at=(15, 0), minutes=30, timed=True, prefix=None, **kw):
    for back in backs:
        await _todo(
            f, f"todo_h_{prefix or title}_{back}", title, back, status="done",
            start=_kst(*at, back=back) if timed else None, minutes=minutes,
            done_at=_kst(*at, back=back), **kw,
        )


async def _get(f, day=_TODAY, now=_NOW, **kw):
    async with f.begin() as s:
        return await GetSuggestionsUseCase(_svc(s)).execute(_USER, day, now=now, **kw)


def _kind(got, kind):
    return [g for g in got if g.kind == kind]


async def _evidence(f, hour=15):
    """평소 하던 시간대를 배운 상태 — 끝냄 기록 5건."""
    async with f.begin() as s:
        repo = BehaviorRepository(s)
        for i in range(6):
            await repo.add_event(
                _USER,
                BehaviorEvent("todo_done", _NOW - timedelta(days=i + 1), f"x{i}",
                              {"hour": hour, "day": _day(i + 1)}),
            )


async def _row(f, todo_id, back, status, *, code="to_today", reason=None, kind="overdue"):
    applied = {"todo_id": todo_id, "previous": {}, "action_index": 0}
    payload = {"title": "x", "actions": [{"label": "l", "patch": {}, "code": code}]}
    if reason:
        payload["dismiss_reason"] = reason
    async with f.begin() as s:
        await SuggestionRepository(s).insert_if_absent(
            Suggestion(
                id=f"sugg_{todo_id}_{back}_{kind}", user_id=_USER, date_key=_day(back),
                kind=kind, todo_id=todo_id, payload=payload, status=status,
                applied=applied if status == "applied" else None, created_at=_NOW,
            )
        )


async def _todo_row(f, todo_id):
    async with f.begin() as s:
        return await TodoRepository(s).find_by_id(todo_id, _USER)


# ── 놓친 할 일 ──────────────────────────────────────────────────────────────


async def test_missed_only_within_7_days(factory):
    await _todo(factory, "todo_in", "7일 전", 7)
    await _todo(factory, "todo_out", "8일 전", 8)
    await _todo(factory, "todo_due", "마감만 최근", 40, due_back=1)
    got = _kind(await _get(factory), "overdue")
    assert {g.todo_id for g in got} == {"todo_in", "todo_due"}
    assert {a.code for g in got for a in g.actions} == {"to_today", "to_tomorrow"}


async def test_messenger_also_skips_todos_over_7_days_late(factory):
    await _todo(factory, "todo_in", "7일 전", 7)
    await _todo(factory, "todo_out", "8일 전", 8)
    seen = []
    await _get(factory, show=lambda cs: seen.extend(cs))
    assert [c.todo_id for c in seen if c.kind == "overdue"] == ["todo_in"]


async def test_old_overdue_does_not_crowd_out_recent_and_cap_is_50(factory):
    for i in range(25):
        await _todo(factory, f"todo_old{i}", f"오래된 {i}", 40)
    for i in range(55):
        await _todo(factory, f"todo_new{i}", f"최근 {i}", 2)
    got = _kind(await _get(factory), "overdue")
    assert len(got) == 50 and all(g.todo_id.startswith("todo_new") for g in got)


async def test_deferred_twice_by_user_is_left_out(factory):
    await _todo(factory, "todo_two", "두 번", 1)
    await _todo(factory, "todo_one", "한 번", 1)
    async with factory.begin() as s:
        repo = BehaviorRepository(s)
        for i, tid in enumerate(["todo_two", "todo_two", "todo_one"]):
            await repo.add_event(
                _USER,
                BehaviorEvent("todo_moved", _NOW - timedelta(days=3, minutes=i), tid,
                              {"from": _day(5), "to": _day(1)}),
            )
    got = _kind(await _get(factory), "overdue")
    assert [g.todo_id for g in got] == ["todo_one"]


async def test_moved_twice_by_suggestion_is_left_out_but_undone_does_not_count(factory):
    for tid in ("todo_two", "todo_one", "todo_old"):
        await _todo(factory, tid, tid, 1)
    await _row(factory, "todo_two", 5, "applied", code="to_today")
    await _row(factory, "todo_two", 3, "applied", code="schedule", kind="free_slot")
    await _row(factory, "todo_one", 3, "applied", code="to_tomorrow")
    await _row(factory, "todo_one", 5, "shown")  # 되돌린 것
    await _row(factory, "todo_old", 31, "applied")
    await _row(factory, "todo_old", 32, "applied")
    got = _kind(await _get(factory), "overdue")
    assert {g.todo_id for g in got} == {"todo_one", "todo_old"}


async def test_not_needed_once_or_dismissed_two_days_is_left_out(factory):
    for tid in ("todo_nn", "todo_twice", "todo_once"):
        await _todo(factory, tid, tid, 3)
    first = _kind(await _get(factory), "overdue")
    async with factory.begin() as s:
        target = next(g for g in first if g.todo_id == "todo_nn")
        await DismissSuggestionUseCase(_svc(s)).execute(_USER, target.id, "not_needed")
    await _row(factory, "todo_twice", 1, "dismissed", reason="not_now")
    await _row(factory, "todo_twice", 2, "dismissed")
    await _row(factory, "todo_once", 1, "dismissed", reason="not_now")
    tomorrow = await _get(factory, _TODAY + timedelta(days=1), _NOW + timedelta(days=1))
    assert {g.todo_id for g in _kind(tomorrow, "overdue")} == {"todo_once"}


# ── 놓친 할 일의 시간 ────────────────────────────────────────────────────────


async def test_no_slot_without_evidence(factory):
    await _todo(factory, "todo_a", "a", 1)
    (g,) = _kind(await _get(factory), "overdue")
    assert g.payload["slot"] is None
    assert [a.code for a in g.actions] == ["to_today", "to_tomorrow"]
    assert g.payload["reason_code"] == "overdue"


async def test_slot_at_usual_time_after_free_slot_max_three(factory):
    await _evidence(factory)
    await _todo(factory, "todo_free", "오늘 일", 0)
    for i in range(4):
        await _todo(factory, f"todo_m{i}", f"놓친 {i}", 2, due_back=1)
    got = await _get(factory)
    (free,) = _kind(got, "free_slot")
    overdue = _kind(got, "overdue")
    assert len(overdue) == 4
    slotted = [g for g in overdue if g.payload["slot"]]
    assert len(slotted) == 3
    starts = [free.payload["slot"]["start"]] + [g.payload["slot"]["start"] for g in slotted]
    assert len(set(starts)) == 4  # 겹치지 않는다
    assert datetime.fromisoformat(free.payload["slot"]["start"]) == _kst(15)
    top = slotted[0]
    assert [a.code for a in top.actions] == ["schedule", "to_today", "to_tomorrow"]
    assert top.actions[0].patch["date_key"] == top.actions[0].patch["due_date_key"] == _day(0)


async def test_schedule_apply_undo_and_busy_slot(factory):
    await _evidence(factory)
    await _todo(factory, "todo_a", "a", 2)
    await _todo(factory, "todo_b", "b", 2)
    a, b = sorted(_kind(await _get(factory), "overdue"), key=lambda g: g.todo_id)
    usual = [g for g in (a, b) if datetime.fromisoformat(g.payload["slot"]["start"]) == _kst(15)]
    assert [g.payload["reason_code"] for g in usual] == ["overdue_usual_time"]
    assert usual[0].payload["reason"] == "11/14에 놓쳤어요 · 평소 15시쯤 하던 일이에요"
    async with factory.begin() as s:
        await ApplySuggestionUseCase(_svc(s)).execute(
            _USER, a.id, now=_NOW, action_code="schedule"
        )
    moved = await _todo_row(factory, "todo_a")
    assert moved.date_key == _day(0)
    assert moved.start_time == datetime.fromisoformat(a.payload["slot"]["start"])
    async with factory.begin() as s:
        await UndoSuggestionUseCase(_svc(s)).execute(_USER, a.id)
    back = await _todo_row(factory, "todo_a")
    assert (back.date_key, back.start_time) == (_day(2), None)

    # 칸이 막혔으면 schedule 은 거절, to_today 는 칸과 상관없이 된다
    start = datetime.fromisoformat(b.payload["slot"]["start"])
    await _todo(factory, "todo_block", "막음", 0, start=start)
    with pytest.raises(AiSuggestionActionInvalidException):
        async with factory.begin() as s:
            await ApplySuggestionUseCase(_svc(s)).execute(
                _USER, b.id, now=_NOW, action_code="schedule"
            )
    async with factory.begin() as s:
        done = await ApplySuggestionUseCase(_svc(s)).execute(
            _USER, b.id, now=_NOW, action_code="to_today"
        )
    assert done.status == "applied"


async def test_schedule_keeps_the_length_of_a_timed_todo(factory):
    await _evidence(factory)
    await _todo(factory, "todo_long", "보고서", 1, start=_kst(14, back=1), minutes=120)
    (g,) = _kind(await _get(factory), "overdue")
    slot = g.payload["slot"]
    length = datetime.fromisoformat(slot["end"]) - datetime.fromisoformat(slot["start"])
    assert length == timedelta(minutes=120)


@pytest.mark.parametrize("change", ["status = 'done'", f"date_key = '{_day(-7)}'"])
async def test_move_refused_when_todo_was_handled_meanwhile(factory, change):
    """목록을 연 뒤 다른 곳에서 끝냈거나 뒤로 옮긴 일은 끌어오지 않는다 — 묶음은 전부 그대로."""
    await _todo(factory, "todo_a", "a", 1)
    await _todo(factory, "todo_b", "b", 1)
    rows = _kind(await _get(factory), "overdue")
    async with factory.begin() as s:
        await s.execute(text(f"UPDATE todos SET {change} WHERE id = 'todo_a'"))
    with pytest.raises(AiSuggestionActionInvalidException):
        async with factory.begin() as s:
            await ApplySuggestionsBatchUseCase(_svc(s)).execute(
                _USER, [r.id for r in rows], "to_today", now=_NOW
            )
    assert (await _todo_row(factory, "todo_a")).date_key != _day(0)
    assert (await _todo_row(factory, "todo_b")).date_key == _day(1)


# ── 습관 ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "backs,expected",
    [
        ((7, 14, 28), True),  # 같은 요일 3일, 하나는 21일 안
        ((28, 35, 42), False),  # 21일 안에 없음
        ((7, 14), False),
        ((1, 2, 3, 4, 14), True),  # 14일 중 5일
        ((1, 2, 3, 4, 15), False),
        ((7, 14, 63), False),  # 56일 밖
    ],
)
async def test_habit_conditions(factory, backs, expected):
    await _habit(factory, "스트레칭", backs)
    assert bool(_kind(await _get(factory), "habit")) is expected


async def test_habit_values(factory):
    await _habit(factory, "  Daily   Review ", (14,), at=(14, 0), minutes=20, tags=("old",))
    await _habit(factory, "daily review", (21,), at=(16, 0), minutes=40, prefix="b")
    await _habit(factory, "Daily Review", (7,), at=(15, 0), minutes=50, tags=("new",), prefix="c")
    got = await _get(factory)
    (h,) = _kind(got, "habit")
    res = SuggestionResponse.from_entity(h)
    assert (res.todo_id, res.title, res.reason_code) == (None, "Daily Review", "habit")
    assert datetime.fromisoformat(res.slot["start"]) == _kst(15)
    assert datetime.fromisoformat(res.slot["end"]) == _kst(15, 40)
    assert [a.code for a in res.actions] == ["add"]
    assert res.actions[0].patch["tags"] == ["new"]
    assert h.todo_id.startswith("habit:") and len(h.todo_id) <= 128


async def test_habit_time_uses_nearest_free_slot_within_two_hours(factory):
    await _habit(factory, "운동", (7, 14, 21), at=(19, 0), timed=False)
    await _todo(factory, "todo_busy", "회식", 0, start=_kst(18, 45), minutes=60)
    (h,) = _kind(await _get(factory), "habit")
    # 시각 없는 일이라 길이는 기본 60분 — 19:45 가 19:00 에서 가장 가까운 빈 칸
    assert datetime.fromisoformat(h.payload["slot"]["start"]) == _kst(19, 45)
    # 앞뒤 2시간이 모두 지났거나 막혔으면 내지 않는다
    assert _kind(await _get(factory, now=_kst(21, 30).astimezone(UTC)), "habit") == []


async def test_habit_time_ignores_bulk_and_late_checks(factory):
    """시각 없는 일을 밤에 몰아서, 또는 다음 날 체크한 시각은 습관 시각이 아니다."""
    for back in (7, 14, 21):  # 두 일을 밤 10시에 함께 체크
        for i, title in enumerate(["독서", "정리"]):
            await _todo(factory, f"todo_{title}_{back}", title, back, status="done",
                        done_at=_kst(22, back=back) + timedelta(seconds=i))
        await _todo(factory, f"todo_late_{back}", "일기", back, status="done",
                    done_at=_kst(20, back=back - 1))  # 하루 늦게 체크
    assert _kind(await _get(factory), "habit") == []
    # 제때 하나씩 끝낸 기록이 있으면 그 시각만 쓴다
    await _todo(factory, "todo_ok", "독서", 28, status="done", done_at=_kst(16, back=28))
    (h,) = _kind(await _get(factory), "habit")
    assert h.payload["title"] == "독서"
    assert datetime.fromisoformat(h.payload["slot"]["start"]) == _kst(16)


async def test_habit_excluded_cases_and_max_two(factory):
    await _habit(factory, "초대", (7, 14, 21), origin="google_invite")
    await _habit(factory, "이미 있음", (7, 14, 21))
    await _todo(factory, "todo_today", " 이미   있음", 0, status="done")
    await _habit(factory, "놓침", (7, 14, 21))
    await _todo(factory, "todo_missed", "놓침", 1)
    for i, title in enumerate(["하나", "둘", "셋"]):
        await _habit(factory, title, (7, 14, 21), at=(12 + i, 0))
    got = _kind(await _get(factory), "habit")
    assert len(got) == 2
    assert {g.payload["title"] for g in got} <= {"하나", "둘", "셋"}
    # 오늘이 아니면 내지 않는다
    tomorrow = await _get(factory, _TODAY + timedelta(days=1), _NOW)
    assert _kind(tomorrow, "habit") == []


async def test_habit_excludes_recurring(factory):
    await _habit(factory, "반복", (7, 14, 21))
    async with factory.begin() as s:
        await s.execute(
            text("UPDATE todos SET series_id = 'todo_series', original_date_key = date_key"
                 " WHERE user_id = :u"),
            {"u": _USER},
        )
    assert _kind(await _get(factory), "habit") == []


async def test_habit_not_shown_when_learning_off(factory):
    await _habit(factory, "a", (7, 14, 21))
    async with factory.begin() as s:
        await s.execute(
            text(
                "INSERT INTO ai_settings (user_id, learning_enabled) VALUES (:u, false)"
            ),
            {"u": _USER},
        )
    assert _kind(await _get(factory), "habit") == []


async def test_habit_dismissal(factory):
    await _habit(factory, "a", (7, 14, 21))
    (h,) = _kind(await _get(factory), "habit")
    async with factory.begin() as s:
        await DismissSuggestionUseCase(_svc(s)).execute(_USER, h.id, "not_now")
    assert _kind(await _get(factory), "habit") == []  # 그날은 다시 안 나옴
    week = (_TODAY + timedelta(days=7), _NOW + timedelta(days=7))
    (again,) = _kind(await _get(factory, *week), "habit")  # 1일 넘김은 다시 나옴
    async with factory.begin() as s:
        await DismissSuggestionUseCase(_svc(s)).execute(_USER, again.id, "not_now")
    two_weeks = (_TODAY + timedelta(days=14), _NOW + timedelta(days=14))
    assert _kind(await _get(factory, *two_weeks), "habit") == []  # 2일이면 30일 동안 안 냄


async def test_habit_not_needed_once_suppresses(factory):
    await _habit(factory, "a", (7, 14, 21))
    (h,) = _kind(await _get(factory), "habit")
    async with factory.begin() as s:
        await DismissSuggestionUseCase(_svc(s)).execute(_USER, h.id, "not_needed")
    week = (_TODAY + timedelta(days=7), _NOW + timedelta(days=7))
    assert _kind(await _get(factory, *week), "habit") == []


async def test_habit_apply_and_undo(factory):
    await _habit(factory, "a", (7, 14, 21), tags=("t",))
    (h,) = _kind(await _get(factory), "habit")
    async with factory.begin() as s:
        applied = await ApplySuggestionUseCase(_svc(s)).execute(
            _USER, h.id, now=_NOW, action_code="add"
        )
    new_id = SuggestionResponse.from_entity(applied).todo_id
    made = await _todo_row(factory, new_id)
    assert (made.title, made.date_key, made.tags) == ("a", _day(0), ["t"])
    assert made.start_time == _kst(15)
    async with factory.begin() as s:  # 앱이 정한 시각 — 시간대 증거가 아니다
        events = await BehaviorRepository(s).list_events_since(_USER, _NOW - timedelta(days=1))
    assert any(e.type == "todo_retimed" and e.todo_id == new_id and e.data.get("source")
               for e in events)
    async with factory.begin() as s:
        undone = await UndoSuggestionUseCase(_svc(s)).execute(_USER, h.id)
    assert SuggestionResponse.from_entity(undone).todo_id is None
    assert await _todo_row(factory, new_id) is None


@pytest.mark.parametrize(
    "change",
    ["title = 'b'", "description = '메모'", "tags = '{z}'", "status = 'done'",
     "deleted_at = now()"],
)
async def test_habit_undo_is_stale_after_edit(factory, change):
    await _habit(factory, "a", (7, 14, 21))
    (h,) = _kind(await _get(factory), "habit")
    async with factory.begin() as s:
        applied = await ApplySuggestionUseCase(_svc(s)).execute(_USER, h.id, now=_NOW)
    new_id = applied.applied["todo_id"]
    async with factory.begin() as s:
        await s.execute(text(f"UPDATE todos SET {change} WHERE id = :id"), {"id": new_id})
    with pytest.raises(AiSuggestionStaleException):
        async with factory.begin() as s:
            await UndoSuggestionUseCase(_svc(s)).execute(_USER, h.id)


async def test_habit_apply_refused_when_slot_taken_or_title_added(factory):
    await _habit(factory, "a", (7, 14, 21))
    (h,) = _kind(await _get(factory), "habit")
    await _todo(factory, "todo_same", "A", 0)
    with pytest.raises(AiSuggestionActionInvalidException):
        async with factory.begin() as s:
            await ApplySuggestionUseCase(_svc(s)).execute(_USER, h.id, now=_NOW)
    async with factory.begin() as s:
        await s.execute(text("DELETE FROM todos WHERE id = 'todo_same'"))
    await _todo(factory, "todo_busy", "b", 0, start=_kst(15))
    with pytest.raises(AiSuggestionActionInvalidException):
        async with factory.begin() as s:
            await ApplySuggestionUseCase(_svc(s)).execute(_USER, h.id, now=_NOW)


# ── 이전에 저장된 행 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", ["drop", "to_today"])
async def test_stored_overdue_deferred_rows_still_work(factory, code):
    await _todo(factory, "todo_a", "a", 40)
    patch = {"date_key": _day(0)} if code == "to_today" else {}
    async with factory.begin() as s:
        await SuggestionRepository(s).insert_if_absent(
            Suggestion(
                id="sugg_legacy", user_id=_USER, date_key=_day(0), kind="overdue",
                todo_id="todo_a", created_at=_NOW,
                payload={"title": "a", "reason_code": "overdue_deferred",
                         "actions": [{"label": "l", "patch": patch, "code": code}]},
            )
        )
    async with factory.begin() as s:
        await ApplySuggestionUseCase(_svc(s)).execute(
            _USER, "sugg_legacy", now=_NOW, action_code=code
        )
    async with factory.begin() as s:
        await UndoSuggestionUseCase(_svc(s)).execute(_USER, "sugg_legacy")
    assert (await _todo_row(factory, "todo_a")).date_key == _day(40)
    async with factory.begin() as s:
        got = await DismissSuggestionUseCase(_svc(s)).execute(_USER, "sugg_legacy")
    assert got.status == "dismissed"


# ── 묶음 ────────────────────────────────────────────────────────────────────


async def _three_missed(factory):
    for i in range(3):
        await _todo(factory, f"todo_{i}", f"놓친 {i}", 2)
    return sorted(_kind(await _get(factory), "overdue"), key=lambda g: g.todo_id)


async def _state(f):
    async with f.begin() as s:
        todos = await s.execute(
            text("SELECT id, date_key FROM todos WHERE user_id = :u ORDER BY id"), {"u": _USER}
        )
        rows = await s.execute(
            text("SELECT id, status FROM ai_suggestions WHERE user_id = :u ORDER BY id"),
            {"u": _USER},
        )
        events = await s.execute(
            text("SELECT type, count(*) FROM ai_behavior_events WHERE user_id = :u"
                 " GROUP BY type ORDER BY type"),
            {"u": _USER},
        )
        return list(todos.all()), list(rows.all()), list(events.all())


async def test_batch_apply_and_undo(factory):
    got = await _three_missed(factory)
    ids = [g.id for g in reversed(got)]
    async with factory.begin() as s:
        applied = await ApplySuggestionsBatchUseCase(_svc(s)).execute(
            _USER, ids, "to_today", now=_NOW
        )
    assert [a.id for a in applied] == ids
    assert all(a.status == "applied" for a in applied)
    todos, _, _ = await _state(factory)
    assert {d for _, d in todos} == {_day(0)}
    async with factory.begin() as s:  # 직접 미룬 것으로 세지 않는다
        events = await BehaviorRepository(s).list_events_since(_USER, _NOW - timedelta(days=1))
    assert build_model(events, _NOW + timedelta(minutes=1), _TODAY).deferrals == {}
    assert build_model(events, _NOW + timedelta(minutes=1), _TODAY).reactions == 1
    async with factory.begin() as s:
        undone = await UndoSuggestionsBatchUseCase(_svc(s)).execute(_USER, ids)
    assert [u.id for u in undone] == ids and all(u.status == "shown" for u in undone)
    todos, _, _ = await _state(factory)
    assert {d for _, d in todos} == {_day(2)}


async def test_batch_apply_rolls_back_on_midway_failure(factory, monkeypatch):
    got = await _three_missed(factory)
    before = await _state(factory)
    with pytest.raises(RuntimeError):
        async with factory.begin() as s:
            svc = _svc(s)
            real = svc.todos.apply_patch
            calls = []

            async def boom(*a, **kw):
                calls.append(1)
                if len(calls) == 3:
                    raise RuntimeError("boom")
                return await real(*a, **kw)

            monkeypatch.setattr(svc.todos, "apply_patch", boom)
            await ApplySuggestionsBatchUseCase(svc).execute(
                _USER, [g.id for g in got], "to_today", now=_NOW
            )
    assert await _state(factory) == before


async def test_batch_with_unknown_id_or_action_changes_nothing(factory):
    got = await _three_missed(factory)
    before = await _state(factory)
    for ids, code, exc in [
        ([got[0].id, "sugg_nope"], "to_today", AiSuggestionNotFoundException),
        ([got[0].id, got[1].id], "add", AiSuggestionActionInvalidException),
    ]:
        with pytest.raises(exc):
            async with factory.begin() as s:
                await ApplySuggestionsBatchUseCase(_svc(s)).execute(_USER, ids, code, now=_NOW)
    assert await _state(factory) == before


async def test_batch_undo_stale_changes_nothing(factory):
    got = await _three_missed(factory)
    ids = [g.id for g in got]
    async with factory.begin() as s:
        await ApplySuggestionsBatchUseCase(_svc(s)).execute(_USER, ids, "to_today", now=_NOW)
    async with factory.begin() as s:
        await s.execute(
            text("UPDATE todos SET date_key = :d WHERE id = 'todo_2'"), {"d": _day(-3)}
        )
    before = await _state(factory)
    with pytest.raises(AiSuggestionStaleException):
        async with factory.begin() as s:
            await UndoSuggestionsBatchUseCase(_svc(s)).execute(_USER, ids)
    assert await _state(factory) == before


async def _applied_habit_and(factory, todo_id, *, code):
    """적용한 습관 하나와, 되돌릴 때 실패할 다른 행 — 지우기가 먼저 일어나면 안 된다."""
    await _habit(factory, "a", (7, 14, 21))
    (h,) = _kind(await _get(factory), "habit")
    async with factory.begin() as s:
        await ApplySuggestionUseCase(_svc(s)).execute(_USER, h.id, now=_NOW)
    await _row(factory, todo_id, 0, "applied" if code == "drop" else "shown", code=code)
    if code == "drop":
        async with factory.begin() as s:  # 옛 내려놓기 — 할 일은 영구 삭제됨
            await s.execute(
                text("UPDATE ai_suggestions SET applied = :a WHERE todo_id = :t"),
                {"a": f'{{"todo_id": "{todo_id}", "previous": {{}}, "dropped": true}}',
                 "t": todo_id},
            )
    return h.id, f"sugg_{todo_id}_0_overdue"


@pytest.mark.parametrize("code", ["drop", "to_today"])
async def test_batch_undo_deletes_nothing_when_another_item_fails(factory, monkeypatch, code):
    habit_id, other_id = await _applied_habit_and(factory, "todo_gone", code=code)
    deleted = []
    for ids in ([habit_id, other_id], [other_id, habit_id]):
        with pytest.raises((AiSuggestionNotFoundException, AiSuggestionActionInvalidException)):
            async with factory.begin() as s:
                svc = _svc(s)

                async def spy(*a):
                    deleted.append(a)

                monkeypatch.setattr(svc.todos, "delete", spy)
                await UndoSuggestionsBatchUseCase(svc).execute(_USER, ids)
    assert deleted == []


async def test_batch_habits_apply_and_undo_as_one_reaction(factory):
    for i, title in enumerate(["하나", "둘"]):
        await _habit(factory, title, (7, 14, 21), at=(12 + i, 0))
    ids = [g.id for g in _kind(await _get(factory), "habit")]
    async with factory.begin() as s:
        applied = await ApplySuggestionsBatchUseCase(_svc(s)).execute(_USER, ids, "add", now=_NOW)
    made = [a.applied["todo_id"] for a in applied]
    assert all([await _todo_row(factory, t) for t in made])
    async with factory.begin() as s:
        await UndoSuggestionsBatchUseCase(_svc(s)).execute(_USER, ids)
        events = await BehaviorRepository(s).list_events_since(_USER, _NOW - timedelta(days=1))
    assert [await _todo_row(factory, t) for t in made] == [None, None]
    model = build_model(events, datetime.now(UTC), _TODAY)
    assert model.reactions == 1 and model.accept["habit"].neg == pytest.approx(0.5, rel=0.01)


def test_schedule_stays_first_whatever_was_pressed():
    model = BehaviorModel(actions={"overdue": {"to_tomorrow": 9.0}})
    candidate = SuggestionCandidate(
        kind="overdue", todo_id="t", title="t", reason="r",
        actions=tuple(SuggestionAction(c, {}, c) for c in ("schedule", "to_today", "to_tomorrow")),
    )
    (got,) = rank([candidate], model, {"wk": "weekday", "dp": "morning"}, "seed")
    assert [a.code for a in got.actions] == ["schedule", "to_tomorrow", "to_today"]


def test_batch_request_limits():
    from pydantic import ValidationError

    ok = ApplySuggestionsBatchRequest(suggestionIds=["a"], actionCode="to_today")
    assert ok.suggestion_ids == ["a"]
    for ids in ([], ["a", "a"], [str(i) for i in range(101)]):
        with pytest.raises(ValidationError):
            ApplySuggestionsBatchRequest(suggestionIds=ids, actionCode="to_today")


# ── 메신저 경로는 그대로 ─────────────────────────────────────────────────────


async def test_messenger_candidates_are_unchanged(factory):
    await _evidence(factory)
    await _todo(factory, "todo_old", "지난 일", 5)
    await _todo(factory, "todo_free", "오늘 일", 0)
    await _habit(factory, "a", (7, 14, 21))
    await _row(factory, "todo_old", 1, "dismissed", reason="not_needed")
    seen = []

    def show(candidates):
        seen.extend(candidates)
        return next(c for c in candidates if c.kind == "overdue")

    (picked,) = await _get(factory, show=show)
    assert {c.kind for c in seen} == {"overdue", "free_slot"}
    old = next(c for c in seen if c.kind == "overdue")
    assert old.todo_id == "todo_old" and old.slot is None
    assert [a.code for a in old.actions] == ["to_today", "to_tomorrow"]
    assert picked.payload["slot"] is None


async def test_messenger_pick_of_an_app_row_has_no_slot_and_moves_to_today(factory):
    await _evidence(factory)
    await _todo(factory, "todo_a", "a", 2)
    (app_row,) = _kind(await _get(factory), "overdue")
    seen = []

    def show(candidates):
        seen.extend(candidates)
        return candidates[0]

    (picked,) = await _get(factory, show=show)
    assert picked.id == app_row.id and seen[0].slot is None
    async with factory.begin() as s:
        await ApplySuggestionUseCase(_svc(s)).execute(
            _USER, picked.id, now=_NOW, action_code="to_today",
            override={"date_key": _day(0)},
        )
    moved = await _todo_row(factory, "todo_a")
    assert (moved.date_key, moved.start_time) == (_day(0), None)
