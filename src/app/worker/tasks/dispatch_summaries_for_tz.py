"""사용자 tz 기반 자동 요약 dispatcher.

매시간 정각에 발사된다. 각 사용자의 timezone 기준 현재 시각이 "1am 대"(01:00 ~ 01:59)인 사용자만
선별해 fan-out한다. DST 중복 방지를 위해 user_settings.last_summary_date_local로 같은 현지 날짜 중복
실행을 차단한다. 부하 분산을 위해 사용자별 결정적 지터를 적용 (0 ~ SUMMARY_JITTER_SECONDS).

겹치는 날짜 우선순위: annual > monthly > weekly
- 1월 1일(현지): annual 트리거 → monthly/weekly skip
- 매월 1일(현지): monthly 트리거 → weekly skip
- 매주 주 시작 요일(현지, `user_settings.week_start` — 월 또는 일): weekly 트리거
  주 시작 요일을 바꾼 직후 주는 `adjust_week_after_start_change` 로 6일/8일(빈 날이 있으면
  최대 13일) 보정한다.

가입 전의 빈 기간은 만들지 않는다 — 마지막 날이 가입일(사용자 tz)보다 앞이고 요약 소스(회고,
진행 중·완료 할 일, 쓸 수 있는 하위 요약)가 없는 기간. 가입 전 날짜로 회고를 적었으면 만든다.

실행일(`last_summary_date_local`)과 PENDING 행을 먼저 커밋한 뒤 작업을 보내므로, 보내지 못하거나
작업이 사라지면 그 회차가 빠진다. PENDING 행이 곧 '보내야 할 것' 이라, 매시간 오래된 PENDING 을
다시 보낸다. 만들던 워커가 죽어 IN_PROGRESS 에 멈춘 것도 PENDING 으로 되돌려 함께 보낸다.
"""
import hashlib
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from functools import partial
from itertools import groupby
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from celery import chain as celery_chain
from kombu.exceptions import OperationalError as BrokerError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.retrospective.domain.models.retro_summary import RetroSummary
from app.retrospective.domain.models.value_objects import SummaryStatus, SummaryType
from app.retrospective.domain.utils.summary_period import adjust_week_after_start_change
from app.retrospective.infrastructure.ai.strategies import SOURCE_TODO_STATUSES, usable_as_source
from app.retrospective.infrastructure.persistence.repositories.journal_entry_repo import (
    JournalEntryRepository,
)
from app.retrospective.infrastructure.persistence.repositories.retro_summary_repo import (
    RetroSummaryRepository,
)
from app.settings.infrastructure.persistence.models.user_settings_model import UserSettingsModel
from app.shared.domain.utils.id import generate_id
from app.shared.domain.utils.period import WeekStart, get_months_in_year, weeks_owned_by_month
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository
from app.user.infrastructure.persistence.models.user_model import UserModel
from app.worker.celery_app import celery_app
from app.worker.db import get_worker_session_factory

# 사용자별 결정적 지터 폭 (초). 0이면 정시 발사. 기본 1800초 = 0~30분 분산.
_log = structlog.get_logger(__name__)

SUMMARY_JITTER_SECONDS = int(os.getenv("SUMMARY_JITTER_SECONDS", "1800"))

# 트리거 현지 시간대 — 01:00 ~ 01:59 사이의 사용자만 dispatch
TRIGGER_HOUR = 1

# 이보다 오래 PENDING·IN_PROGRESS 면 작업이 사라진 것으로 본다. 지터(최대 30분)와 연간 묶음
# (최대 65개)이 순서를 기다리는 시간보다 길게 — 겹쳐 보내도 먼저 끝난 쪽이 있으면 워커가 건너뛴다.
STALE_PENDING_AFTER = timedelta(hours=3)
# 이보다 오래된 것은 포기한다(사용자가 다시 요청하면 된다).
STALE_PENDING_UNTIL = timedelta(hours=24)
# 다음 정각에 또 보내기 전에 만료시킨다 — 워커가 멈춰 있는 동안 같은 요약이 매시간 쌓이지 않게.
RESEND_EXPIRES_SECONDS = 3500


def _user_jitter_seconds(user_id: str) -> int:
    """사용자별 결정적 지터 — 같은 사용자는 항상 같은 초 만큼 지연."""
    if SUMMARY_JITTER_SECONDS <= 0:
        return 0
    digest = hashlib.sha256(user_id.encode()).hexdigest()
    return int(digest, 16) % SUMMARY_JITTER_SECONDS


def _resolve_schedule_type(local_date: date, week_start: WeekStart = "mon") -> str | None:
    """
    Returns: "annual" | "monthly" | "weekly" | None
    - 1월 1일 → annual
    - 매월 1일 (1/1 제외) → monthly
    - 주 시작 요일 (1일 제외) → weekly
    - 그 외 → None
    """
    if local_date.month == 1 and local_date.day == 1:
        return "annual"
    if local_date.day == 1:
        return "monthly"
    if local_date.weekday() == (0 if week_start == "mon" else 6):
        return "weekly"
    return None


async def _get_or_create_summary(
    summary_repo: RetroSummaryRepository,
    user_id: str,
    summary_type: SummaryType,
    period_start: date,
    period_end: date,
) -> RetroSummary | None:
    existing = await summary_repo.find_by_period(user_id, summary_type, period_start)
    now = datetime.now(UTC)
    summary, needs_save = _reconcile_summary(
        existing, user_id, summary_type, period_start, period_end, now
    )
    if summary is None:
        return None
    return await summary_repo.save(summary) if needs_save else summary


def _reconcile_summary(
    existing: RetroSummary | None,
    user_id: str,
    summary_type: SummaryType,
    period_start: date,
    period_end: date,
    now: datetime,
) -> tuple[RetroSummary | None, bool]:
    """_get_or_create_summary 의 순수 버전 — 이미 batch 조회된 existing 을 받아 DB 를
    다시 조회하지 않는다. annual 처럼 다수 period 를 순회할 때 N+1 조회를 피하기 위해
    분리(읽기만 batch 화, 저장 로직/조건은 기존과 동일하게 유지).

    Returns: (enqueue 대상 summary 또는 None, save 필요 여부).
    COMPLETED 는 (None, False) — 재생성 불필요. PENDING/IN_PROGRESS 는 (existing, False)
    — 이미 대기 중이므로 저장 없이 그대로 enqueue.
    """
    if existing:
        if existing.status == SummaryStatus.COMPLETED:
            return None, False
        if existing.status in (SummaryStatus.PENDING, SummaryStatus.IN_PROGRESS):
            return existing, False
        existing.status = SummaryStatus.PENDING
        existing.content = None
        existing.edited_content = None  # 재생성 시 편집 오버라이드 초기화 (AI 원본으로 복구)
        existing.updated_at = now
        return existing, True

    summary = RetroSummary(
        id=generate_id("summ"),
        user_id=user_id,
        summary_type=summary_type,
        period_start=period_start,
        period_end=period_end,
        status=SummaryStatus.PENDING,
        content=None,
        created_at=now,
    )
    return summary, True


# [start, end] 안에서 요약 소스(회고·할 일)가 있는 날짜(YYYY-MM-DD)를 돌려주는 함수.
SourceDays = Callable[[date, date], Awaitable[set[str]]]


async def _source_days(session: AsyncSession, user_id: str, start: date, end: date) -> set[str]:
    """주간 strategy 가 읽는 것과 같은 소스 — 회고와 진행 중·완료 할 일."""
    entries = await JournalEntryRepository(session).find_by_period(user_id, start, end)
    todos = await TodoRepository(session).find_by_date_range(
        user_id, start.isoformat(), end.isoformat()
    )
    return {e.date_key for e in entries} | {
        t.date_key for t in todos if t.status in SOURCE_TODO_STATUSES
    }


def _has_day(days: set[str], start: date, end: date) -> bool:
    return any(start.isoformat() <= day <= end.isoformat() for day in days)


async def _build_chain_for_user(
    summary_repo: RetroSummaryRepository,
    user_id: str,
    schedule_type: str,
    local_today: date,
    week_start: WeekStart,
    signup_date: date,
    source_days: SourceDays,
) -> list:
    """모든 summary 단계가 동일한 `generate_summary_task` 사용.

    데이터 소스 정책은 task 내부 strategy 에서 결정 (weekly=entries,
    monthly=hybrid, annual=hybrid). 따라서 dispatcher 는 fan-out 만 담당.

    `signup_date` 전에 끝났고 소스가 없는 기간은 행도 작업도 만들지 않는다(있던 행도 그대로).
    """
    from app.worker.tasks.generate_summary import generate_summary_task

    def _enqueue(summary, *, notify: bool):
        tasks.append(
            generate_summary_task.si(
                summary.id, user_id, send_notification=notify
            ).set(queue="ai_tasks", priority=2)
        )

    tasks: list = []

    if schedule_type == "annual":
        year = local_today.year - 1
        now = datetime.now(UTC)
        months = get_months_in_year(year)
        weeks_by_month = {
            m_start: weeks_owned_by_month(m_start.year, m_start.month, week_start)
            for m_start, _ in months
        }

        # 이 해의 모든 week/month period_start 를 모아 타입별 1회씩 batch 조회
        # (기존: period 마다 개별 find_by_period → 사용자당 최대 ~65회 조회).
        all_week_starts = [w_start for weeks in weeks_by_month.values() for w_start, _ in weeks]
        existing_weeks = {
            s.period_start: s
            for s in await summary_repo.find_by_periods(user_id, SummaryType.WEEKLY, all_week_starts)
        }
        existing_months = {
            s.period_start: s
            for s in await summary_repo.find_by_periods(
                user_id, SummaryType.MONTHLY, [m_start for m_start, _ in months]
            )
        }
        existing_annual = await summary_repo.find_by_period(
            user_id, SummaryType.ANNUAL, date(year, 1, 1)
        )

        # 주 시작 요일을 바꾼 해에는 옛 경계로 만든 주간 요약이 새 경계 주와 겹친다 —
        # 겹치는 주는 다시 만들지 않는다(이미 만든 요약은 다시 계산하지 않는다는 정책).
        all_weeks = [w for weeks in weeks_by_month.values() for w in weeks]
        covered = await _covered_by_other_weeks(summary_repo, user_id, all_weeks)

        # 가입 전에 끝난 주가 있을 때만 소스를 한 번에 읽는다.
        days: set[str] = set()
        if any(w_end < signup_date for _, w_end in all_weeks):
            days = await source_days(all_weeks[0][0], all_weeks[-1][1])
        sourced_weeks = {
            (w_start, w_end)
            for w_start, w_end in all_weeks
            if _has_day(days, w_start, w_end) or usable_as_source(existing_weeks.get(w_start))
        }
        year_has_source = False

        for m_start, m_end in months:
            for w_start, w_end in weeks_by_month[m_start]:
                if (w_start, w_end) in covered:
                    continue
                if w_end < signup_date and (w_start, w_end) not in sourced_weeks:
                    continue
                week_summary, needs_save = _reconcile_summary(
                    existing_weeks.get(w_start), user_id, SummaryType.WEEKLY, w_start, w_end, now
                )
                if week_summary:
                    if needs_save:
                        week_summary = await summary_repo.save(week_summary)
                    _enqueue(week_summary, notify=False)
            month_has_source = usable_as_source(existing_months.get(m_start)) or any(
                week in sourced_weeks for week in weeks_by_month[m_start]
            )
            year_has_source = year_has_source or month_has_source
            if m_end < signup_date and not month_has_source:
                continue
            month_summary, needs_save = _reconcile_summary(
                existing_months.get(m_start),
                user_id,
                SummaryType.MONTHLY,
                m_start,
                m_end,
                now,
            )
            if month_summary:
                if needs_save:
                    month_summary = await summary_repo.save(month_summary)
                _enqueue(month_summary, notify=False)

        if date(year, 12, 31) < signup_date and not year_has_source:
            return tasks
        annual_summary, needs_save = _reconcile_summary(
            existing_annual, user_id, SummaryType.ANNUAL, date(year, 1, 1), date(year, 12, 31), now
        )
        if annual_summary:
            if needs_save:
                annual_summary = await summary_repo.save(annual_summary)
            _enqueue(annual_summary, notify=True)

    elif schedule_type == "monthly":
        last_month_last_day = local_today - timedelta(days=1)
        m_start = last_month_last_day.replace(day=1)
        m_end = last_month_last_day
        month_weeks = weeks_owned_by_month(m_start.year, m_start.month, week_start)
        covered = await _covered_by_other_weeks(summary_repo, user_id, month_weeks)
        sourced_weeks = set()
        if m_end < signup_date or any(w_end < signup_date for _, w_end in month_weeks):
            days = await source_days(month_weeks[0][0], month_weeks[-1][1])
            existing = await summary_repo.find_by_periods(
                user_id, SummaryType.WEEKLY, [w_start for w_start, _ in month_weeks]
            )
            usable_starts = {s.period_start for s in existing if usable_as_source(s)}
            sourced_weeks = {
                (w_start, w_end)
                for w_start, w_end in month_weeks
                if _has_day(days, w_start, w_end) or w_start in usable_starts
            }
        for w_start, w_end in month_weeks:
            if (w_start, w_end) in covered:
                continue
            if w_end < signup_date and (w_start, w_end) not in sourced_weeks:
                continue
            week_summary = await _get_or_create_summary(
                summary_repo, user_id, SummaryType.WEEKLY, w_start, w_end
            )
            if week_summary:
                _enqueue(week_summary, notify=False)
        if m_end < signup_date and not sourced_weeks:
            return tasks
        month_summary = await _get_or_create_summary(
            summary_repo, user_id, SummaryType.MONTHLY, m_start, m_end
        )
        if month_summary:
            _enqueue(month_summary, notify=True)

    elif schedule_type == "weekly":
        # local_today 가 주 시작 요일이므로 지난주 = 어제까지 7일.
        week_end = local_today - timedelta(days=1)
        week_begin = week_end - timedelta(days=6)
        # 직전 주간 요약이 바로 앞 주와 경계가 어긋나면(주 시작 요일을 바꿈) 이번 주만 보정.
        previous = await summary_repo.find_latest_before(user_id, SummaryType.WEEKLY, week_begin)
        adjusted = adjust_week_after_start_change(
            week_begin, week_end, previous.period_end if previous else None
        )
        if adjusted is not None and (
            adjusted[1] >= signup_date or _has_day(await source_days(*adjusted), *adjusted)
        ):
            week_summary = await _get_or_create_summary(
                summary_repo, user_id, SummaryType.WEEKLY, *adjusted
            )
            if week_summary:
                _enqueue(week_summary, notify=True)

    return tasks


async def _covered_by_other_weeks(
    summary_repo: RetroSummaryRepository, user_id: str, weeks: list[tuple[date, date]]
) -> set[tuple[date, date]]:
    """다른 시작일의 주간 요약과 겹치는 주 — 주 시작 요일 변경 전 경계로 만든 요약이 있는 주."""
    if not weeks:
        return set()
    existing = await summary_repo.find_overlapping(
        user_id, SummaryType.WEEKLY, min(w[0] for w in weeks), max(w[1] for w in weeks)
    )
    return {
        (w_start, w_end)
        for w_start, w_end in weeks
        if any(
            s.period_start != w_start and s.period_start <= w_end and s.period_end >= w_start
            for s in existing
        )
    }


async def _resend_stale_pending(
    factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    from app.worker.tasks.generate_summary import generate_summary_task

    async with factory.begin() as session:
        summary_repo = RetroSummaryRepository(session)
        window = (now - STALE_PENDING_UNTIL, now - STALE_PENDING_AFTER)
        await summary_repo.reset_stale_in_progress(*window)
        stale = await summary_repo.find_stale_pending(*window)
    for user_id, group in groupby(stale, key=lambda s: s.user_id):
        summaries = list(group)
        try:
            # 처음 보낼 때와 같이 순서대로, 알림은 마지막(가장 긴 기간) 하나만.
            celery_chain(
                *(
                    generate_summary_task.si(
                        s.id, user_id, send_notification=s is summaries[-1]
                    ).set(queue="ai_tasks", priority=2, expires=RESEND_EXPIRES_SECONDS)
                    for s in summaries
                )
            ).apply_async()
        except BrokerError:
            _log.warning("dispatch_summaries.resend_failed", user_id=user_id, exc_info=True)
            continue
        _log.warning("dispatch_summaries.resent_stale", user_id=user_id, count=len(summaries))


@celery_app.task(name="worker.dispatch_summaries_for_tz")
async def dispatch_summaries_for_tz_task() -> None:
    """매시간 정각 발사. 현지 1am 사용자 전원 fan-out."""
    factory = get_worker_session_factory()
    now_utc = datetime.now(UTC)

    # 1. user_settings에서 자동 요약 활성 사용자 + user.timezone JOIN 조회
    async with factory.begin() as session:
        stmt = (
            select(
                UserModel.id,
                UserModel.timezone,
                UserSettingsModel.last_summary_date_local,
                UserSettingsModel.auto_summary_weekly,
                UserSettingsModel.auto_summary_monthly,
                UserSettingsModel.auto_summary_yearly,
                UserSettingsModel.week_start,
                UserModel.created_at,
            )
            .join(UserSettingsModel, UserSettingsModel.user_id == UserModel.id)
            .where(
                or_(
                    UserSettingsModel.auto_summary_weekly.is_(True),
                    UserSettingsModel.auto_summary_monthly.is_(True),
                    UserSettingsModel.auto_summary_yearly.is_(True),
                )
            )
        )
        result = await session.execute(stmt)
        rows = result.all()

    for row in rows:
        (
            user_id, tz_str, last_local_date, weekly_on, monthly_on, yearly_on, week_start,
            created_at,
        ) = row
        try:
            tz = ZoneInfo(tz_str)
        except (ZoneInfoNotFoundError, ValueError):
            # 잘못된 tz 는 skip — 이 사용자는 자동 요약이 영영 안 돈다. 데이터 정정이 필요하다.
            _log.warning(
                "dispatch_summaries.invalid_timezone", user_id=user_id, timezone=tz_str
            )
            continue

        local_now = now_utc.astimezone(tz)
        if local_now.hour != TRIGGER_HOUR:
            continue
        local_today = local_now.date()

        # DST 중복 방지 — 같은 현지 날짜에 이미 실행했으면 skip
        if last_local_date == local_today:
            continue

        schedule_type = _resolve_schedule_type(local_today, week_start)
        if schedule_type is None:
            continue

        # 사용자별 auto_summary_* 설정과 schedule_type 매칭
        type_to_flag = {
            "annual": yearly_on,
            "monthly": monthly_on,
            "weekly": weekly_on,
        }
        if not type_to_flag[schedule_type]:
            continue

        countdown = _user_jitter_seconds(user_id)

        try:
            async with factory.begin() as session:
                summary_repo = RetroSummaryRepository(session)
                chain_tasks = await _build_chain_for_user(
                    summary_repo,
                    user_id,
                    schedule_type,
                    local_today,
                    week_start,
                    created_at.astimezone(tz).date(),
                    partial(_source_days, session, user_id),
                )
                # last_summary_date_local 갱신 (DST 중복 방지)
                settings_model = await session.get(UserSettingsModel, user_id)
                if settings_model is not None:
                    settings_model.last_summary_date_local = local_today
                    settings_model.updated_at = now_utc

            if chain_tasks:
                celery_chain(*chain_tasks).apply_async(countdown=countdown)
        except Exception:
            # 사용자별 격리 경계 — 한 사용자의 실패가 뒤 사용자의 요약을 막지 않게.
            _log.exception("dispatch_summaries.user_failed", user_id=user_id)

    await _resend_stale_pending(factory, now_utc)
