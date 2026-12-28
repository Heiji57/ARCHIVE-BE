"""언제 보낼지 — 순수 함수. 시각은 모두 aware datetime(사용자 tz 또는 UTC)."""

from collections.abc import Iterable
from datetime import date, datetime, timedelta

from app.settings.domain.models.preferences import QuietHours, parse_hhmm

JUST_STARTED = timedelta(minutes=2)  # leadMinutes 0 — 방금 시작한 것
GAP_START_WINDOW = timedelta(minutes=5)
MIN_GAP = timedelta(minutes=30)
FREE_PER_DAY = 2
FREE_SPACING = timedelta(hours=2)
RETRO_CATCH_UP = timedelta(hours=1)


def reminder_due(start: datetime, now: datetime, lead_minutes: int) -> bool:
    """시작 N분 전이 됐고 아직 시작 전. N=0 이면 방금 시작한 것."""
    if lead_minutes == 0:
        return now - JUST_STARTED < start <= now
    return now < start <= now + timedelta(minutes=lead_minutes)


def gap_starting(
    busy: Iterable[tuple[datetime, datetime]],
    work_start: datetime,
    work_end: datetime,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """일하는 시간 안에서 방금(5분 안) 시작한 30분 이상의 빈 구간."""
    cursor = work_start
    gaps: list[tuple[datetime, datetime]] = []
    for start, end in sorted(busy):
        if start > cursor:
            gaps.append((cursor, min(start, work_end)))
        cursor = max(cursor, end)
        if cursor >= work_end:
            break
    if cursor < work_end:
        gaps.append((cursor, work_end))
    for start, end in gaps:
        if end - start >= MIN_GAP and start <= now < start + GAP_START_WINDOW:
            return start, end
    return None


def retro_target(
    local_now: datetime, at: str, quiet: QuietHours, sent: date | None
) -> date | None:
    """지금 보낼 회고 알림의 **대상 날짜**. 방해 금지와 겹치면 끝난 뒤(자정을 넘겨도 원래 날짜)."""
    if quiet.contains(local_now):
        return None
    today = local_now.date()
    for day in (today - timedelta(days=1), today):
        if sent is not None and sent >= day:
            continue
        scheduled = datetime.combine(day, parse_hhmm(at), local_now.tzinfo)
        effective = quiet.ends_after(scheduled)
        if effective <= local_now < effective + RETRO_CATCH_UP:
            return day
    return None
