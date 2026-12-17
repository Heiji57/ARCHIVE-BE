"""`rrule_to_rule` — Google 반복 원본의 RRULE → ARCHIVE RecurrenceRule.

- 옮길 수 있는 규칙은 `rule_to_rrule` 로 되돌렸을 때 같은 의미가 된다(왕복).
- 같은 날짜 집합을 만들 수 없는 규칙(COUNT, 날짜 기준 월간, EXDATE 등)은 None.
- 시각이 붙은 UNTIL 은 일정 시간대의 날짜로 바꾼다.
"""

from zoneinfo import ZoneInfo

import pytest

from app.todo.domain.models.todo import RecurrenceRule
from app.todo.domain.utils.recurrence import rrule_to_rule, rule_to_rrule

_SEOUL = ZoneInfo("Asia/Seoul")
_MON = "2026-08-24"  # 월요일


@pytest.mark.parametrize(
    ("rrule", "start", "expected"),
    [
        ("RRULE:FREQ=DAILY", _MON, RecurrenceRule(unit="day", interval=1)),
        ("RRULE:FREQ=WEEKLY;INTERVAL=1", _MON, RecurrenceRule(unit="week", interval=1)),
        (
            "RRULE:FREQ=WEEKLY;UNTIL=20260810;INTERVAL=1",
            "2026-07-27",
            RecurrenceRule(unit="week", interval=1, until="2026-08-10"),
        ),
        (
            "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR",
            _MON,
            RecurrenceRule(unit="week", interval=1, weekdays=(0, 2, 4)),
        ),
        (
            "RRULE:FREQ=WEEKLY;WKST=MO;INTERVAL=2;BYDAY=TU,MO",
            _MON,
            RecurrenceRule(unit="week", interval=2, weekdays=(0, 1)),
        ),
        (
            "RRULE:FREQ=MONTHLY;BYDAY=4MO",
            _MON,
            RecurrenceRule(unit="month", interval=1, month_week=4),
        ),
        (
            "RRULE:FREQ=MONTHLY;BYDAY=-1MO",
            "2026-08-31",
            RecurrenceRule(unit="month", interval=1, month_week=-1),
        ),
        ("RRULE:FREQ=YEARLY;INTERVAL=1", _MON, RecurrenceRule(unit="year", interval=1)),
    ],
)
def test_supported_rules_convert_and_round_trip(rrule, start, expected):
    rule = rrule_to_rule([rrule], start, _SEOUL)
    assert rule == expected
    assert rrule_to_rule([rule_to_rrule(rule, start)], start, _SEOUL) == rule


def test_until_with_time_uses_event_timezone_date():
    # 2026-09-14 20:00 KST = 11:00Z — 마지막 회차는 서울 날짜로 9/14.
    rule = rrule_to_rule(
        ["RRULE:FREQ=WEEKLY;WKST=MO;UNTIL=20260914T110000Z;INTERVAL=1"], "2026-07-28", _SEOUL
    )
    assert rule == RecurrenceRule(unit="week", interval=1, until="2026-09-14")


@pytest.mark.parametrize(
    "recurrence",
    [
        ["RRULE:FREQ=WEEKLY;COUNT=5"],
        ["RRULE:FREQ=MONTHLY"],  # 날짜 기준 월간 — ARCHIVE 는 n번째 요일만
        ["RRULE:FREQ=MONTHLY;BYMONTHDAY=15"],
        ["RRULE:FREQ=MONTHLY;BYDAY=4TU"],  # 시작일(월) 요일과 다름
        ["RRULE:FREQ=MONTHLY;BYDAY=5MO"],
        ["RRULE:FREQ=YEARLY;BYMONTH=3"],
        ["RRULE:FREQ=DAILY;BYDAY=MO"],
        ["RRULE:FREQ=HOURLY"],
        ["RRULE:FREQ=WEEKLY;WKST=SU;INTERVAL=2;BYDAY=MO,SA"],  # 주 시작에 따라 날짜가 달라짐
        ["RRULE:FREQ=WEEKLY", "EXDATE;TZID=Asia/Seoul:20260831T220000"],
        ["EXRULE:FREQ=WEEKLY"],
        ["RRULE:FREQ=WEEKLY;INTERVAL=0"],
        ["RRULE:FREQ=WEEKLY;UNTIL=nope"],
        [],
    ],
)
def test_rules_archive_cannot_express_return_none(recurrence):
    assert rrule_to_rule(recurrence, _MON, _SEOUL) is None
