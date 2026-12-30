"""자동 정리는 가입 전의 빈 기간을 만들지 않는다 — 실제 DB.

건너뛰는 기간 = 마지막 날이 가입일(사용자 tz)보다 앞 **이고** 요약 소스(회고, 진행 중·완료 할 일)가
없음. 주간·월간·연간이 같다. 둘 중 하나라도 아니면 예전과 같이 만든다.
"""
from datetime import UTC, date, datetime

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.retrospective.domain.models.value_objects import SummaryType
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
        tasks = await dispatch._build_tasks_for_user(
            RetroSummaryRepository(s),
            _U,
            [SummaryType(kind)],
            today,
            signup,
            lambda start, end: dispatch._source_days(s, _U, start, end),
            lambda start, end: dispatch._has_daily_records(s, _U, start, end),
        )
    async with f() as s:
        rows = await s.execute(
            text("SELECT summary_type, period_start FROM retro_summaries WHERE user_id = :u"),
            {"u": _U},
        )
        made = {(r[0], r[1]) for r in rows}
    assert len(tasks) == len(made)
    return made


_PERIODS = {
    "monthly": (date(2027, 1, 1), ("monthly", date(2026, 12, 1)), "2026-12-04", date(2026, 12, 31)),
    "annual": (date(2027, 1, 1), ("annual", date(2026, 1, 1)), "2026-03-04", date(2026, 12, 31)),
}


@pytest.mark.parametrize("kind", ["monthly", "annual"])
async def test_period_holding_signup_is_made_without_records(factory, kind):
    today, expected, _, end = _PERIODS[kind]

    assert await _build(factory, kind, today, end) == {expected}


@pytest.mark.parametrize("kind", ["monthly", "annual"])
@pytest.mark.parametrize(
    ("record", "made"),
    [(None, False), ("retro", True), ("done", True), ("in-progress", True), ("not-start", False)],
)
async def test_period_before_signup_needs_retro_or_started_todo(factory, kind, record, made):
    today, expected, day, _ = _PERIODS[kind]
    if record == "retro":
        await _retro(factory, day)
    elif record:
        await _todo(factory, day, record)

    assert await _build(factory, kind, today, today) == ({expected} if made else set())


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

    sent: list[str] = []

    async def no_resend(*_):
        return None

    monkeypatch.setattr(dispatch, "datetime", _Monday1am)
    monkeypatch.setattr(
        dispatch.Signature, "apply_async", lambda self, **_: sent.append(self.args[0])
    )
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
    assert len(sent) == int(made_weekly)
    assert last == date(2026, 12, 14)  # 만들 것이 없어도 실행일은 남긴다
