"""월간·연간은 날마다 일일 회고를, 없으면 그날의 할 일을 읽는다. 자동 정리는 그날 차례인 종류를
하나씩 따로 보낸다 — 실제 DB.
"""
from datetime import UTC, date, datetime, timedelta

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.retrospective.domain.models.journal_entry import JournalEntry
from app.retrospective.domain.models.retro_summary import RetroSummary
from app.retrospective.domain.models.value_objects import (
    RetroType,
    SummaryStatus,
    SummaryType,
)
from app.retrospective.domain.utils.written_entry import is_written
from app.retrospective.infrastructure.ai import prompt_builder
from app.retrospective.infrastructure.ai.prompt_builder import (
    CalendarEventInput,
    build_prompt_annual,
    build_prompt_monthly,
)
from app.retrospective.infrastructure.ai.strategies import get_strategy
from app.todo.domain.models.todo import Todo
from app.todo.domain.models.value_objects import TaskStatus
from app.worker.tasks import dispatch_summaries_for_tz as dispatch

_U = "usr_daily_records"


@pytest.fixture
async def factory():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)

    async def clean():
        async with f.begin() as s:
            await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": _U})

    await clean()
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO users (id, email, created_at, country, timezone) VALUES"
                " (:u, 'daily-records@example.invalid', '2025-01-01', 'KR', 'Asia/Seoul')"
            ),
            {"u": _U},
        )
    yield f
    await clean()
    await engine.dispose()


async def _retro(f, day: str, content: str, retro_type: str = "daily") -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO journal_entries"
                " (id, user_id, date_key, retro_type, title, content, created_at)"
                " VALUES (:id, :u, :d, :k, '제목', :c, now())"
            ),
            {"id": f"ent_{retro_type}_{day}", "u": _U, "d": day, "k": retro_type, "c": content},
        )


async def _todo(f, day: str, title: str, status: str = "done", description: str = "") -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, date_key, title, status, description, created_at)"
                " VALUES (:id, :u, :d, :t, :st, :desc, now())"
            ),
            {"id": f"todo_{day}_{title}"[:60], "u": _U, "d": day, "t": title, "st": status,
             "desc": description},
        )


async def _completed(f, kind: str, start: str, content: str) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO retro_summaries (id, user_id, summary_type, period_start,"
                " period_end, status, content, created_at)"
                " VALUES (:id, :u, :k, :d, :d, 'completed', :c, now())"
            ),
            {"id": f"summ_{kind}_{start}", "u": _U, "k": kind,
             "d": date.fromisoformat(start), "c": content},
        )


_RANGES = {
    SummaryType.MONTHLY: (date(2026, 3, 1), date(2026, 3, 31)),
    SummaryType.ANNUAL: (date(2026, 1, 1), date(2026, 12, 31)),
}


async def _prompt(f, kind: SummaryType) -> str | None:
    start, end = _RANGES[kind]
    summary = RetroSummary(
        id="summ_period",
        user_id=_U,
        summary_type=kind,
        period_start=start,
        period_end=end,
        status=SummaryStatus.IN_PROGRESS,
        content=None,
        created_at=datetime(2027, 1, 1, tzinfo=UTC),
    )
    async with f() as s:
        return await get_strategy(kind).build_prompt(s, summary, "", "ko")


def _body(prompt: str) -> str:
    return prompt.split("INPUT DATA — ", 1)[1]


@pytest.mark.parametrize("kind", [SummaryType.MONTHLY, SummaryType.ANNUAL])
async def test_each_day_is_the_retro_or_else_the_todos(factory, kind):
    await _retro(factory, "2026-03-04", "배포 자동화\n## 메모\n둘째 줄")
    await _todo(factory, "2026-03-04", "회고있는날할일")
    await _retro(factory, "2026-03-05", "  \n ")  # 빈 회고는 없는 것
    await _todo(factory, "2026-03-05", "끝낸일", description="긴설명")
    await _todo(factory, "2026-03-05", "하던일", "in-progress")
    await _todo(factory, "2026-03-05", "시작전일", "not-start")
    await _todo(factory, "2026-03-09", "할일만")

    prompt = await _prompt(factory, kind)
    body = _body(prompt)

    assert "- [2026-03-04] 제목\n    배포 자동화\n    ## 메모\n    둘째 줄" in body
    assert (
        "- [2026-03-05] (no retrospective — from todos)\n"
        "    [DONE] 끝낸일\n    [IN_PROGRESS] 하던일"
    ) in body
    assert "- [2026-03-09] (no retrospective — from todos)\n    [DONE] 할일만" in body
    assert "[Month 2026-03 — days with a retrospective: 1, days from todos only: 2]" in body
    for absent in ("회고있는날할일", "시작전일", "긴설명", "- [2026-03-05] 제목"):
        assert absent not in body
    assert "never write it as finished" in prompt
    assert "do not invent any of that" in prompt
    assert "`(YYYY-MM-DD)`" in prompt and "(YYYY-MM)" not in prompt
    assert not [line for line in body.splitlines() if line.startswith("#")]


async def test_annual_marks_months_with_nothing(factory):
    await _retro(factory, "2026-03-04", "본문")
    await _todo(factory, "2026-11-30", "할일")

    body = _body(await _prompt(factory, SummaryType.ANNUAL))

    for month in (1, 2, 4, 5, 6, 7, 8, 9, 10, 12):
        empty = "no record (no retrospective, no finished or ongoing todo)"
        assert f"[Month 2026-{month:02d} — {empty}]" in body
    assert "[Month 2026-11 — days with a retrospective: 0, days from todos only: 1]" in body


@pytest.mark.parametrize("kind", [SummaryType.MONTHLY, SummaryType.ANNUAL])
async def test_todos_alone_make_a_summary(factory, kind):
    await _todo(factory, "2026-03-09", "할일만")

    assert "할일만" in _body(await _prompt(factory, kind))


@pytest.mark.parametrize("kind", [SummaryType.MONTHLY, SummaryType.ANNUAL])
async def test_summaries_and_other_retro_types_are_not_read(factory, kind):
    await _completed(factory, "monthly", "2026-03-01", "월간요약본문")
    await _completed(factory, "weekly", "2026-03-02", "주간요약본문")
    await _retro(factory, "2026-03-02", "주간회고본문", retro_type="weekly")
    assert await _prompt(factory, kind) is None

    await _retro(factory, "2026-03-03", "일일본문")
    prompt = await _prompt(factory, kind)

    assert "일일본문" in prompt
    for absent in ("월간요약본문", "주간요약본문", "주간회고본문"):
        assert absent not in prompt


def _entry(day: date, content: str) -> JournalEntry:
    return JournalEntry(
        id=f"ent_{day}",
        user_id=_U,
        date_key=day.isoformat(),
        retro_type=RetroType.DAILY,
        title=f"T{day}",
        content=content,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _done(day: date, title: str, status: TaskStatus = TaskStatus.DONE) -> Todo:
    return Todo(
        id=f"todo_{day}_{title}",
        user_id=_U,
        date_key=day.isoformat(),
        title=title,
        status=status,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _days(start: date, count: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(count)]


_EVENTS = [CalendarEventInput(d.isoformat(), "회의" * 500, None, None)
           for d in _days(date(2026, 1, 1), 365)]


def test_long_year_keeps_every_day_within_the_limit():
    days = _days(date(2026, 1, 1), 365)
    short = {d: f"짧은 글 {d} 끝" for d in days[::10]}
    entries = [_entry(d, short.get(d, "긴" * 5_000)) for d in days]
    limit = prompt_builder._MAX_ANNUAL_BODY_CHARS
    months = [f"2026-{m:02d}" for m in range(1, 13)]

    body = prompt_builder._render_daily_records(months, entries, [], limit)
    prompt = build_prompt_annual(date(2026, 1, 1), entries, [], "", "ko", _EVENTS)

    assert limit * 0.95 < len(body) <= limit
    for d in days:
        assert f"- [{d}] T{d}" in body
    for content in short.values():
        assert content in body  # 짧은 글은 그대로
    # 캘린더는 남은 자리만 — 회고 부분은 캘린더가 있어도 같다.
    assert body in prompt
    assert len(_body(prompt)) <= limit + 500  # 머리말·맺음말


def test_thousands_of_todos_keep_every_month_and_retros_come_first():
    """1~6월은 긴 회고, 7~12월은 하루 30건의 할 일."""
    days = _days(date(2026, 1, 1), 365)
    retro_days = [d for d in days if d.month <= 6]
    todo_days = [d for d in days if d.month > 6]
    entries = [_entry(d, "긴" * 5_000) for d in retro_days]
    todos = [_done(d, f"{n:02d}" + "일" * 300) for d in todo_days for n in range(30)]
    todos += [_done(d, "하던것", TaskStatus.IN_PROGRESS) for d in todo_days]
    limit = prompt_builder._MAX_ANNUAL_BODY_CHARS
    months = [f"2026-{m:02d}" for m in range(1, 13)]

    body = prompt_builder._render_daily_records(months, entries, todos, limit)

    assert len(body) <= limit
    for d in retro_days:
        assert f"- [{d}] T{d}" in body
    for d in todo_days:
        assert f"- [{d}] (no retrospective — from todos)\n    [DONE] 00" in body
    assert "more todos)" in body
    assert "일" * 100 not in body  # 제목은 짧게
    todo_part = body[body.index("[Month 2026-07"):]
    floor = limit * prompt_builder._TODO_FLOOR_RATIO
    assert floor * 0.8 < len(todo_part) <= floor + 1_000
    assert len(body) - len(todo_part) > limit * 0.75  # 회고가 먼저


def test_todos_use_the_room_retros_leave():
    days = _days(date(2026, 3, 1), 31)
    todos = [_done(d, f"할일 {d} {n}") for d in days[1:] for n in range(40)]

    prompt = build_prompt_monthly(days[0], [_entry(days[0], "짧다")], todos, "", "ko")

    # 다 넣어도 상한 안이면 자르지 않는다.
    assert all(f"할일 {t.date_key} " in prompt for t in todos)
    assert "more todos" not in prompt and "truncated" not in prompt


def test_long_month_stays_within_the_monthly_limit():
    days = _days(date(2026, 3, 1), 31)
    entries = [_entry(d, "긴" * 20_000) for d in days]
    limit = prompt_builder._MAX_MONTHLY_BODY_CHARS

    body = prompt_builder._render_daily_records(["2026-03"], entries, [], limit)
    prompt = build_prompt_monthly(days[0], entries, [], "", "ko", _EVENTS)

    assert limit * 0.95 < len(body) <= limit
    assert all(f"- [{d}] T{d}" in body for d in days)
    assert len(_body(prompt)) <= limit + 500


# ── 자동 정리 ────────────────────────────────────────────────────────────


async def _run_dispatch(
    f, monkeypatch, now: datetime, weekly: bool, monthly: bool, yearly: bool, fail: str = ""
):
    """보낸 작업마다 (종류, 시작일, 알림)."""
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO user_settings (user_id, auto_summary_weekly,"
                " auto_summary_monthly, auto_summary_yearly) VALUES (:u, :w, :m, :y)"
            ),
            {"u": _U, "w": weekly, "m": monthly, "y": yearly},
        )

    class _Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    sent: list[tuple[str, bool]] = []

    def apply_async(self, **kw):
        assert "link" not in self.options and "countdown" in kw  # 서로 기대지 않는다
        sent.append((self.args[0], self.kwargs["send_notification"]))
        if len(sent) == 1 and fail:
            raise dispatch.BrokerError(fail)

    async def no_resend(*_):
        return None

    monkeypatch.setattr(dispatch, "datetime", _Now)
    monkeypatch.setattr(dispatch.Signature, "apply_async", apply_async)
    monkeypatch.setattr(dispatch, "_resend_stale_pending", no_resend)
    monkeypatch.setattr(dispatch, "get_worker_session_factory", lambda: f)

    await dispatch.dispatch_summaries_for_tz_task.run()

    async with f() as s:
        rows = await s.execute(
            text("SELECT id, summary_type, period_start FROM retro_summaries WHERE user_id = :u"),
            {"u": _U},
        )
        names = {r[0]: (r[1], r[2]) for r in rows}
    ids = [i for i, _ in sent]
    assert len(ids) == len(set(ids)) == len(names)  # 같은 요약을 두 번 보내지 않는다
    return [(*names[i], notify) for i, notify in sent]


# 2027-01-01 은 금요일(월 시작이면 주간 차례가 아니다). 서울 01:30.
_JAN_1_2027 = datetime(2026, 12, 31, 16, 30, tzinfo=UTC)
_M12 = ("monthly", date(2026, 12, 1))
_A26 = ("annual", date(2026, 1, 1))


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ((True, True, True), [(*_M12, False), (*_A26, True)]),
        ((False, True, True), [(*_M12, False), (*_A26, True)]),
        ((True, False, True), [(*_A26, True)]),
        ((False, False, True), [(*_A26, True)]),
        ((True, True, False), [(*_M12, True)]),
        ((False, True, False), [(*_M12, True)]),
        ((True, False, False), []),
    ],
)
async def test_january_first(factory, monkeypatch, flags, expected):
    assert await _run_dispatch(factory, monkeypatch, _JAN_1_2027, *flags) == expected


# 2029-01-01 은 월요일 — 1일이 주 시작 요일.
_JAN_1_2029 = datetime(2028, 12, 31, 16, 30, tzinfo=UTC)
_W = ("weekly", date(2028, 12, 25))
_M = ("monthly", date(2028, 12, 1))
_A = ("annual", date(2028, 1, 1))


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ((True, True, True), [(*_W, False), (*_M, False), (*_A, True)]),
        ((True, True, False), [(*_W, False), (*_M, True)]),
        ((True, False, True), [(*_W, False), (*_A, True)]),
        ((True, False, False), [(*_W, True)]),
        ((False, True, False), [(*_M, True)]),
    ],
)
async def test_first_day_that_starts_a_week(factory, monkeypatch, flags, expected):
    assert await _run_dispatch(factory, monkeypatch, _JAN_1_2029, *flags) == expected


async def test_first_of_month_makes_only_the_monthly(factory, monkeypatch):
    march_1 = datetime(2027, 2, 28, 16, 30, tzinfo=UTC)  # 월요일인 1일
    # 주간을 끄면 월간 하나 — 그 달의 주간은 만들지 않는다.
    sent = await _run_dispatch(factory, monkeypatch, march_1, False, True, True)

    assert sent == [("monthly", date(2027, 2, 1), True)]


async def test_one_failed_send_does_not_block_the_others(factory, monkeypatch):
    sent = await _run_dispatch(
        factory, monkeypatch, _JAN_1_2029, True, True, True, fail="down"
    )

    assert len(sent) == 3


# ── 쓰지 않은 템플릿 ─────────────────────────────────────────────────────


_CUSTOM = "**오늘 한 일**\n- 업무:\n\n**기분**\n"


@pytest.mark.parametrize(
    "content",
    [
        "## 오늘 한 일\n\n## 배운 것\n\n## 내일 할 일\n\n## 느낀 점",
        "## 오늘 한 일\n\n- \n* [ ]\n- [x] \n1. \n> \n---\n&nbsp;\n***",
        "  \n ",
        "**오늘 한 일**\n\n- 업무:\n**기분**",  # 사용자 템플릿 그대로
    ],
)
def test_unwritten_body(content):
    assert not is_written(content, [_CUSTOM])


@pytest.mark.parametrize(
    "content",
    [
        "## 오늘 한 일\n배포\n## 배운 것",
        "## 오늘 한 일\n- 배포",
        "- [ ] 문서 쓰기",
        "> 좋았다",
        "#123 해결",
        "2026.",
        "1. 회의",
        "**오늘 한 일**\n- 업무: 배포\n**기분**",  # 템플릿에 한 줄을 채움
        "**기분**",  # 템플릿의 일부만 남긴 것은 손댄 것
    ],
)
def test_written_body(content):
    assert is_written(content, [_CUSTOM])


async def _template(f, content: str) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO retro_templates (id, user_id, name, retro_type, content,"
                " is_default, created_at) VALUES ('tmpl_daily_records', :u, '내 것', 'daily',"
                " :c, false, now())"
            ),
            {"u": _U, "c": content},
        )


@pytest.mark.parametrize("kind", [SummaryType.MONTHLY, SummaryType.ANNUAL])
async def test_opened_but_unwritten_retro_leaves_the_todos(factory, kind):
    await _template(factory, _CUSTOM)
    await _retro(factory, "2026-03-04", "## 오늘 한 일\n\n## 느낀 점")
    await _retro(factory, "2026-03-05", _CUSTOM)
    await _todo(factory, "2026-03-04", "기본템플릿날")
    await _todo(factory, "2026-03-05", "내템플릿날")

    body = _body(await _prompt(factory, kind))

    assert "기본템플릿날" in body and "내템플릿날" in body
    assert "제목" not in body


async def test_only_unwritten_retros_is_an_empty_week_too(factory):
    await _retro(factory, "2026-03-04", "## 오늘 한 일")
    week = RetroSummary(
        id="summ_w",
        user_id=_U,
        summary_type=SummaryType.WEEKLY,
        period_start=date(2026, 3, 2),
        period_end=date(2026, 3, 8),
        status=SummaryStatus.IN_PROGRESS,
        content=None,
        created_at=datetime(2027, 1, 1, tzinfo=UTC),
    )
    async with factory() as s:
        assert await get_strategy(SummaryType.WEEKLY).build_prompt(s, week, "", "ko") is None
        assert await dispatch._source_days(s, _U, date(2026, 3, 2), date(2026, 3, 8)) == set()
        assert not await dispatch._has_daily_records(s, _U, date(2026, 3, 1), date(2026, 3, 31))


# ── 반복 할 일 ───────────────────────────────────────────────────────────


async def _series(f, start: str, title: str, status: str = "not-start") -> str:
    base = f"todo_series_{title}"
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, date_key, title, status, recurrence_rule,"
                " created_at) VALUES (:id, :u, :d, :t, :st,"
                " CAST(:r AS jsonb), now())"
            ),
            {"id": base, "u": _U, "d": start, "t": title, "st": status,
             "r": '{"unit": "week", "interval": 1}'},
        )
    return base


async def _occurrence(
    f, base: str, slot: str, status: str, moved_to: str | None = None, deleted: bool = False
) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, date_key, title, status, series_id,"
                " original_date_key, created_at, deleted_at) VALUES (:id, :u, :d, :t, :st, :b,"
                " :o, now(), CASE WHEN :del THEN now() END)"
            ),
            {"id": f"{base}_{slot}"[:60], "u": _U, "d": moved_to or slot,
             "t": f"회차{slot}", "st": status, "b": base, "o": slot, "del": deleted},
        )


@pytest.mark.parametrize("kind", [SummaryType.MONTHLY, SummaryType.ANNUAL])
async def test_finished_recurring_occurrences_are_read(factory, kind):
    base = await _series(factory, "2026-03-02", "운동")  # 3/2, 9, 16, 23, 30
    await _occurrence(factory, base, "2026-03-02", "done")
    await _occurrence(factory, base, "2026-03-09", "in-progress", moved_to="2026-03-11")
    await _occurrence(factory, base, "2026-03-16", "cancelled")
    await _occurrence(factory, base, "2026-03-23", "done", deleted=True)

    body = _body(await _prompt(factory, kind))

    assert "- [2026-03-02] (no retrospective — from todos)\n    [DONE] 회차2026-03-02" in body
    moved = "- [2026-03-11] (no retrospective — from todos)\n    [IN_PROGRESS] 회차2026-03-09"
    assert moved in body
    for absent in ("2026-03-09]", "2026-03-16", "2026-03-23", "2026-03-30", "운동"):
        assert absent not in body


async def test_recurring_todo_counts_as_a_source_before_signup(factory):
    base = await _series(factory, "2026-03-02", "운동")
    async with factory() as s:
        march = (date(2026, 3, 1), date(2026, 3, 31))
        assert not await dispatch._has_daily_records(s, _U, *march)  # 시작 안 한 회차뿐
        await _occurrence(factory, base, "2026-03-09", "done")
        assert await dispatch._has_daily_records(s, _U, *march)
        assert await dispatch._source_days(s, _U, *march) == {"2026-03-09"}


async def test_occurrence_moved_out_of_the_period_is_not_read(factory):
    base = await _series(factory, "2026-03-02", "운동")
    await _occurrence(factory, base, "2026-03-30", "done", moved_to="2026-04-01")

    assert await _prompt(factory, SummaryType.MONTHLY) is None


async def test_occurrence_moved_into_the_period_is_read(factory):
    base = await _series(factory, "2026-02-23", "운동")
    await _occurrence(factory, base, "2026-02-23", "done", moved_to="2026-03-01")

    assert "- [2026-03-01]" in _body(await _prompt(factory, SummaryType.MONTHLY))


async def test_done_series_counts_only_the_first_and_touched_occurrences(factory):
    """완료한 할 일을 반복으로 바꾸면 손대지 않은 회차도 완료로 보인다 — 한 일이 아니다."""
    base = await _series(factory, "2026-03-02", "운동", status="done")
    await _occurrence(factory, base, "2026-03-16", "done")

    body = _body(await _prompt(factory, SummaryType.MONTHLY))

    assert "- [2026-03-02] (no retrospective — from todos)\n    [DONE] 운동" in body
    assert "- [2026-03-16]" in body
    for absent in ("2026-03-09", "2026-03-23", "2026-03-30"):
        assert absent not in body


async def test_cancelled_first_occurrence_of_a_done_series_is_not_read(factory):
    base = await _series(factory, "2026-03-02", "운동", status="done")
    await _occurrence(factory, base, "2026-03-02", "cancelled")

    assert await _prompt(factory, SummaryType.MONTHLY) is None
