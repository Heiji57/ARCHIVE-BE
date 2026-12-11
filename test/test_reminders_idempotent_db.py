"""예약 알림·주간 이메일이 겹쳐 돌아도 하루(주) 한 번만 — 실제 DB.

버그: 설정을 잠금 없이 읽고(오늘 아직 안 보냄) 보낸 뒤 발송일을 찍었다. 두 작업이 겹치면(beat
중복, 느린 실행) 둘 다 보냈다. 주간 메일은 SMTP 뒤 같은 트랜잭션에서 날짜를 찍어 커밋이 실패하면
다음 beat 에 또 보냈다.

지금: 보내기 전에 조건부 UPDATE 로 발송일을 선점(`claim_sent`, 이미 오늘이면 0행). 알림은 선점과
같은 트랜잭션, 메일은 선점 커밋 뒤에 보낸다(at-most-once). SMTP 실패면 선점을 푼다.
"""
import asyncio
from datetime import UTC, date, datetime

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.settings.domain.models.preferences import DayEndReminder
from app.settings.domain.models.user_settings import UserSettings
from app.settings.infrastructure.persistence.repositories.user_settings_repo import (
    UserSettingsRepository,
)
from app.shared.domain.exceptions.external import EmailDeliveryFailedException
from app.worker.tasks import reminders
from app.worker.tasks.reminders import _Target

_USER = "usr_remind_idem"
_SEOUL_TZ = "Asia/Seoul"
# 2026-11-16 은 월요일. 18:10 KST = 09:10 UTC, 09:10 KST = 00:10 UTC.
_DAY_END_NOW = datetime(2026, 11, 16, 9, 10, tzinfo=UTC)
_WEEKLY_NOW = datetime(2026, 11, 16, 0, 10, tzinfo=UTC)
_TODAY = date(2026, 11, 16)


@pytest.fixture
async def factory(monkeypatch):
    from zoneinfo import ZoneInfo

    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": _USER})
            await s.execute(
                text(
                    "INSERT INTO users (id, email, country, timezone, created_at)"
                    " VALUES (:u, 'remind-idem@example.invalid', 'KR', :tz, now())"
                ),
                {"u": _USER, "tz": _SEOUL_TZ},
            )
            await UserSettingsRepository(s).save(
                UserSettings(
                    user_id=_USER,
                    email_digest="weekly",
                    day_end_reminder=DayEndReminder(enabled=True, at="18:00"),
                )
            )
    except OSError:
        await engine.dispose()
        pytest.skip("test DB unavailable")

    target = _Target(_USER, "remind-idem@example.invalid", ZoneInfo(_SEOUL_TZ))

    async def only_target(session):  # type: ignore[no-untyped-def]
        return [target]

    published: list[str] = []

    async def record_publish(redis, notification):  # type: ignore[no-untyped-def]
        published.append(notification.id)

    monkeypatch.setattr(reminders, "get_worker_session_factory", lambda: f)
    monkeypatch.setattr(reminders, "_targets", only_target)
    monkeypatch.setattr(reminders, "_publish", record_publish)
    f.published = published  # type: ignore[attr-defined]
    yield f
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": _USER})
    await engine.dispose()


async def _count(f, sql: str):  # type: ignore[no-untyped-def]
    async with f.begin() as s:
        return (await s.execute(text(sql), {"u": _USER})).scalar_one()


async def test_overlapping_day_end_runs_notify_once(factory):
    await asyncio.gather(
        reminders._for_each_user(reminders._day_end_reminder, _DAY_END_NOW),
        reminders._for_each_user(reminders._day_end_reminder, _DAY_END_NOW),
    )
    assert await _count(factory, "SELECT count(*) FROM notifications WHERE user_id = :u") == 1
    assert await _count(
        factory, "SELECT last_day_end_reminder_date FROM user_settings WHERE user_id = :u"
    ) == _TODAY
    # 다음 beat 도 다시 보내지 않는다.
    await reminders._for_each_user(reminders._day_end_reminder, _DAY_END_NOW)
    assert await _count(factory, "SELECT count(*) FROM notifications WHERE user_id = :u") == 1


async def test_overlapping_weekly_email_runs_send_once(factory, monkeypatch):
    sent: list[str] = []

    async def fake_send(to, subject, body):  # type: ignore[no-untyped-def]
        await asyncio.sleep(0.05)  # 겹친 작업이 그사이 끼어들 틈
        sent.append(to)

    monkeypatch.setattr(reminders, "send_email", fake_send)
    await asyncio.gather(
        reminders._for_each_user(reminders._weekly_email, _WEEKLY_NOW),
        reminders._for_each_user(reminders._weekly_email, _WEEKLY_NOW),
    )
    assert sent == ["remind-idem@example.invalid"]
    assert await _count(
        factory, "SELECT last_weekly_email_date FROM user_settings WHERE user_id = :u"
    ) == _TODAY


async def test_weekly_email_smtp_failure_releases_claim_for_retry(factory, monkeypatch):
    async def failing_send(to, subject, body):  # type: ignore[no-untyped-def]
        raise EmailDeliveryFailedException("smtp down")

    monkeypatch.setattr(reminders, "send_email", failing_send)
    await reminders._for_each_user(reminders._weekly_email, _WEEKLY_NOW)
    assert await _count(
        factory, "SELECT last_weekly_email_date FROM user_settings WHERE user_id = :u"
    ) is None

    sent: list[str] = []

    async def ok_send(to, subject, body):  # type: ignore[no-untyped-def]
        sent.append(to)

    monkeypatch.setattr(reminders, "send_email", ok_send)
    await reminders._for_each_user(reminders._weekly_email, _WEEKLY_NOW)
    assert sent == ["remind-idem@example.invalid"]


async def test_weekly_email_finds_adjusted_week_summary_by_end_date(factory, monkeypatch):
    """주 시작 요일을 바꾼 주의 요약(6일 등)은 시작일이 today-7 이 아니어도 메일에 실린다."""
    from app.retrospective.domain.models.retro_summary import RetroSummary
    from app.retrospective.domain.models.value_objects import SummaryStatus, SummaryType
    from app.retrospective.infrastructure.persistence.repositories.retro_summary_repo import (
        RetroSummaryRepository,
    )

    async with factory.begin() as s:
        await RetroSummaryRepository(s).save(
            RetroSummary(
                id="summ_remind_idem_6d",
                user_id=_USER,
                summary_type=SummaryType.WEEKLY,
                period_start=date(2026, 11, 10),  # 6일 주(11/10~11/15)
                period_end=date(2026, 11, 15),
                status=SummaryStatus.COMPLETED,
                content=None,
                edited_content="보정된 주의 첫 문단",
                created_at=datetime.now(UTC),
            )
        )
    bodies: list[str] = []

    async def capture(to, subject, body):  # type: ignore[no-untyped-def]
        bodies.append(body)

    monkeypatch.setattr(reminders, "send_email", capture)
    await reminders._for_each_user(reminders._weekly_email, _WEEKLY_NOW)
    assert len(bodies) == 1 and "보정된 주의 첫 문단" in bodies[0]
