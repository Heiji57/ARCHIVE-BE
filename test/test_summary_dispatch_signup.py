"""자동 정리는 가입 전의 빈 기간을 만들지 않는다 — 실제 DB.

건너뛰는 기간 = 마지막 날이 가입일(사용자 tz)보다 앞 **이고** 요약 소스(회고, 진행 중·완료 할 일)가
없음. 둘 중 하나라도 아니면 예전과 같이 만든다.
"""
from datetime import UTC, date, datetime

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.retrospective.infrastructure.persistence.repositories.retro_summary_repo import (
    RetroSummaryRepository,
)
from app.worker.tasks import dispatch_summaries_for_tz as dispatch

_U = "usr_signup_skip"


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
                "INSERT INTO users (id, email, created_at, country, timezone)"
                " VALUES (:u, 'signup-skip@example.invalid', now(), 'KR', 'Asia/Seoul')"
            ),
            {"u": _U},
        )
    yield f
    await clean()
    await engine.dispose()


async def _retro(f, day: str) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO journal_entries"
                " (id, user_id, date_key, retro_type, title, content, created_at)"
                " VALUES (:id, :u, :d, 'daily', 't', 'c', now())"
            ),
            {"id": f"ent_{day}", "u": _U, "d": day},
        )


async def _todo(f, day: str, status: str) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, date_key, title, status, created_at)"
                " VALUES (:id, :u, :d, 't', :st, now())"
            ),
            {"id": f"todo_{day}_{status}", "u": _U, "d": day, "st": status},
        )


async def _build(f, kind: str, today: date, signup: date) -> set[tuple[str, date]]:
    """dispatcher 가 만든 (종류, 시작일) — 만든 task 수와 행 수가 같은지도 본다."""
    async with f.begin() as s:
        tasks = await dispatch._build_chain_for_user(
            RetroSummaryRepository(s),
            _U,
            kind,
            today,
            "mon",
            signup,
            lambda start, end: dispatch._source_days(s, _U, start, end),
        )
    async with f() as s:
        rows = await s.execute(
            text("SELECT summary_type, period_start FROM retro_summaries WHERE user_id = :u"),
            {"u": _U},
        )
        made = {(r[0], r[1]) for r in rows}
    assert len(tasks) == len(made)
    return made


_DEC_WEEKS = {("weekly", date(2026, 12, d)) for d in (14, 21, 28)}


async def test_annual_for_december_signup_starts_at_signup(factory):
    made = await _build(factory, "annual", date(2027, 1, 1), date(2026, 12, 16))

    # 가입일(수)이 든 12/14 주부터, 12월 월간, 연간. 1~11월과 12/7 주는 없다.
    # 12/28 주는 majority-day 로 12월 것이다.
    assert made == _DEC_WEEKS | {("monthly", date(2026, 12, 1)), ("annual", date(2026, 1, 1))}


# 1/1(금) 가입이면 12/28 주(1/3 끝)는 가입일이 든 기간이라 만든다.
_WEEK_HOLDING_JAN_1 = ("weekly", date(2026, 12, 28))


async def test_annual_after_the_year_makes_only_the_week_holding_signup(factory):
    assert await _build(factory, "annual", date(2027, 1, 1), date(2027, 1, 1)) == {
        _WEEK_HOLDING_JAN_1
    }


async def test_annual_long_after_the_year_makes_nothing(factory):
    assert await _build(factory, "annual", date(2027, 1, 1), date(2027, 2, 1)) == set()


async def test_backdated_retro_keeps_week_month_and_year(factory):
    await _retro(factory, "2026-03-04")

    made = await _build(factory, "annual", date(2027, 1, 1), date(2027, 1, 1))

    assert made == {
        ("weekly", date(2026, 3, 2)),
        ("monthly", date(2026, 3, 1)),
        ("annual", date(2026, 1, 1)),
        _WEEK_HOLDING_JAN_1,
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [("done", True), ("in-progress", True), ("not-start", False)],
)
async def test_backdated_todo_counts_only_when_started(factory, status, expected):
    await _todo(factory, "2026-12-08", status)

    made = await _build(factory, "weekly", date(2026, 12, 14), date(2026, 12, 20))

    assert made == ({("weekly", date(2026, 12, 7))} if expected else set())


async def test_weekly_signup_midweek_and_on_the_next_day(factory):
    # 지난 주 12/7~12/13: 마지막 날에 가입했으면 만들고, 다음 날 가입이면 만들지 않는다.
    assert await _build(factory, "weekly", date(2026, 12, 14), date(2026, 12, 14)) == set()
    assert await _build(factory, "weekly", date(2026, 12, 14), date(2026, 12, 13)) == {
        ("weekly", date(2026, 12, 7))
    }


async def test_monthly_signup_midmonth_skips_earlier_weeks(factory):
    made = await _build(factory, "monthly", date(2027, 1, 1), date(2026, 12, 16))

    assert made == _DEC_WEEKS | {("monthly", date(2026, 12, 1))}


async def test_monthly_signup_after_month_keeps_week_holding_signup(factory):
    # 12월 귀속 주 중 12/28 주만 1/3 에 끝나 가입일(1/1)이 들어 있다. 12월 월간은 없다.
    assert await _build(factory, "monthly", date(2027, 1, 1), date(2027, 1, 1)) == {
        ("weekly", date(2026, 12, 28))
    }


async def test_completed_weekly_summary_counts_as_month_source(factory):
    async with factory.begin() as s:
        await s.execute(
            text(
                "INSERT INTO retro_summaries (id, user_id, summary_type, period_start,"
                " period_end, status, content, created_at) VALUES ('summ_signup_w', :u,"
                " 'weekly', '2026-11-09', '2026-11-15', 'completed', 'x', now())"
            ),
            {"u": _U},
        )

    async with factory.begin() as s:
        tasks = await dispatch._build_chain_for_user(
            RetroSummaryRepository(s), _U, "monthly", date(2026, 12, 1), "mon",
            date(2026, 12, 1), lambda start, end: dispatch._source_days(s, _U, start, end),
        )

    async with factory() as s:
        rows = await s.execute(
            text("SELECT summary_type, period_start, status FROM retro_summaries"
                 " WHERE user_id = :u ORDER BY 1, 2"),
            {"u": _U},
        )
        got = [tuple(r) for r in rows]
    # 11/30 주(12/6 끝)는 가입일 뒤까지라 만들고, 있던 완료 행은 그대로.
    assert got == [
        ("monthly", date(2026, 11, 1), "pending"),
        ("weekly", date(2026, 11, 9), "completed"),
    ]
    assert len(tasks) == 1


@pytest.mark.parametrize(
    ("created_at", "made_weekly"),
    [
        # UTC 로는 12/13(일)이지만 서울에서는 12/14(월) 가입 — 지난 주는 가입 전이다.
        (datetime(2026, 12, 13, 16, 0, tzinfo=UTC), False),
        # 서울 12/13(일) 23:00 가입 — 지난 주에 가입일이 들어 있다.
        (datetime(2026, 12, 13, 14, 0, tzinfo=UTC), True),
    ],
)
async def test_dispatcher_uses_local_signup_date(factory, monkeypatch, created_at, made_weekly):
    async with factory.begin() as s:
        await s.execute(
            text("UPDATE users SET created_at = :c WHERE id = :u"), {"c": created_at, "u": _U}
        )
        await s.execute(
            text("INSERT INTO user_settings (user_id) VALUES (:u)"), {"u": _U}
        )

    class _Monday1am(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 13, 16, 30, tzinfo=UTC)  # 서울 12/14 01:30

    sent: list[int] = []

    class _Chain:
        def __init__(self, *tasks):
            self._n = len(tasks)

        def apply_async(self, **_):
            sent.append(self._n)

    async def no_resend(*_):
        return None

    monkeypatch.setattr(dispatch, "datetime", _Monday1am)
    monkeypatch.setattr(dispatch, "celery_chain", _Chain)
    monkeypatch.setattr(dispatch, "_resend_stale_pending", no_resend)
    monkeypatch.setattr(dispatch, "get_worker_session_factory", lambda: factory)

    await dispatch.dispatch_summaries_for_tz_task.run()

    async with factory() as s:
        count = await s.scalar(
            text("SELECT count(*) FROM retro_summaries WHERE user_id = :u"), {"u": _U}
        )
        last = await s.scalar(
            text("SELECT last_summary_date_local FROM user_settings WHERE user_id = :u"),
            {"u": _U},
        )
    assert count == int(made_weekly)
    assert sent == ([1] if made_weekly else [])
    assert last == date(2026, 12, 14)  # 만들 것이 없어도 실행일은 남긴다
