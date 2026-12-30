"""규칙 기반 추천 — LLM 없이 만든다(비용 0, 결정적). 이유 문장도 템플릿.

| 종류 | 규칙 | 행동 |
|---|---|---|
| overdue | 놓친 할 일(아래 `is_missed`) | (배웠으면 칸에 넣기) / 오늘로 / 내일로 |
| habit | 오늘 할 일에 없지만 비슷한 때 자주 끝낸 일 | 추가 |
| free_slot | 오늘의 시간 없는 할 일 + 일하는 시간 안 빈 칸(기본 길이) | 그 칸에 넣기 |
| commit_match | 오늘 커밋 메시지와 제목이 겹치는 끝내지 않은 할 일 | 끝냄으로 |

`unscheduled_long`(빈 칸보다 긴 일 나눠 넣기)은 2차 범위.

학습(`BehaviorModel`)을 넘기면 빈 칸은 "평소 하던 시간"부터, 길이는 태그별로 실제 걸린
만큼 찾고, 놓친 할 일에도 오늘의 칸을 붙인다. 순서·노출은 `suggestion_ranker.rank` 가 따로 정한다.
"""

import hashlib
import re
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from statistics import median

from app.ai.domain.models.learning import BehaviorModel
from app.ai.domain.models.snapshots import TodoSnapshot
from app.ai.domain.models.suggestion import Suggestion, SuggestionAction, SuggestionCandidate
from app.ai.domain.services.behavior_model import bulk_checked
from app.ai.domain.services.suggestion_ranker import (
    estimate_minutes,
    hour_profile,
    is_usual_hour,
    slot_score,
)

# 놓친 할 일
MISSED_WINDOW_DAYS = 7  # 지난 지 이만큼까지(메신저도 같다)
HISTORY_DAYS = 30  # 옮김·넘김 기록을 보는 기간
DEFER_LIMIT = 2  # 직접 이만큼 뒤로 미뤘으면 뺀다
SUGGESTED_MOVE_LIMIT = 2  # 추천으로 이만큼 옮겨도 안 했으면 뺀다
DISMISSED_DAYS_LIMIT = 2  # 이만큼의 날에 넘겼으면 뺀다(not_needed 는 한 번에)
MAX_OVERDUE = 50
MAX_OVERDUE_SLOT = 3
MESSENGER_MAX_OVERDUE = 10
# 습관
HABIT_HISTORY_DAYS = 56
HABIT_WEEKDAY_COUNT = 3  # 같은 요일에 끝낸 날 수
HABIT_WEEKDAY_RECENT_DAYS = 21
HABIT_RECENT_WINDOW_DAYS = 14
HABIT_RECENT_COUNT = 5
HABIT_SLOT_RANGE = timedelta(hours=2)
MAX_HABIT = 2

MAX_FREE_SLOT = 3
MAX_COMMIT_MATCH = 3
_SLOT_GRANULARITY = timedelta(minutes=15)
_GAP_GRANULARITY = timedelta(minutes=5)  # 메신저의 "지금부터" 빈 구간
MOVE_CODES = ("to_today", "to_tomorrow", "schedule")

_TEXT: dict[str, dict[str, str]] = {
    "ko": {
        "overdue_reason": "{md} 마감이 지났어요",
        "to_today": "오늘로",
        "to_tomorrow": "내일로",
        "free_reason": "일하는 시간에 빈 칸이 있어요",
        "free_label": "{start}~{end}에 넣기",
        "commit_reason": "커밋 '{message}'과(와) 맞아요",
        "mark_done": "끝냄으로",
        "missed_usual": "{md}에 놓쳤어요",
        "habit_weekday": "{weekday}에 자주 하던 일이에요",
        "habit_recent": "요즘 자주 하던 일이에요",
        "weekdays": "월요일,화요일,수요일,목요일,금요일,토요일,일요일",
        "add_label": "{start}~{end}에 추가",
        "usual_time": "평소 {hour}시쯤 하던 일이에요",
        "usual_length": "보통 {minutes}분 걸렸어요",
    },
    "en": {
        "overdue_reason": "Past due since {md}",
        "to_today": "Move to today",
        "to_tomorrow": "Move to tomorrow",
        "free_reason": "There is a free slot in your work hours",
        "free_label": "Schedule {start}–{end}",
        "commit_reason": "Matches commit '{message}'",
        "mark_done": "Mark done",
        "missed_usual": "Missed on {md}",
        "habit_weekday": "You often do this on {weekday}",
        "habit_recent": "You've been doing this often lately",
        "weekdays": "Mondays,Tuesdays,Wednesdays,Thursdays,Fridays,Saturdays,Sundays",
        "add_label": "Add {start}–{end}",
        "usual_time": "You usually do this around {hour}:00",
        "usual_length": "Usually takes {minutes} min",
    },
}


def texts(locale: str | None) -> dict[str, str]:
    base = (locale or "ko").split("-")[0].split("_")[0].lower()
    return _TEXT.get(base, _TEXT["en"])


def _md(date_key: str) -> str:
    d = date.fromisoformat(date_key)
    return f"{d.month}/{d.day}"


# ── 놓친 할 일 ─────────────────────────────────────────────────────────────


def _due(todo: TodoSnapshot) -> str:
    return todo.due_date_key or todo.date_key


def _action_code(row: Suggestion) -> str:
    applied = row.applied or {}
    actions = row.actions
    index = applied.get("action_index", 0)
    return actions[index].code if 0 <= index < len(actions) else ""


def _dismissed_too_often(rows: Iterable[Suggestion]) -> bool:
    dismissed = [r for r in rows if r.status == "dismissed"]
    return any(r.payload.get("dismiss_reason") == "not_needed" for r in dismissed) or (
        len({r.date_key for r in dismissed}) >= DISMISSED_DAYS_LIMIT
    )


def missed_todos(
    overdue: list[TodoSnapshot],
    today: date,
    deferrals: dict[str, int],
    history: list[Suggestion],
) -> list[TodoSnapshot]:
    """지난 일 중 깜빡하고 놓친 것만 — 오래됐거나 계속 안 할 것 같은 일은 뺀다.

    `history` 는 최근 `HISTORY_DAYS` 일의 적용·넘김 추천 행(되돌린 것은 다시 shown 이라 없다).
    """
    rows: dict[str, list[Suggestion]] = {}
    for r in history:
        ids = {r.todo_id, (r.applied or {}).get("todo_id", r.todo_id)}
        for todo_id in ids:
            rows.setdefault(todo_id, []).append(r)

    def is_missed(todo: TodoSnapshot) -> bool:
        if (today - date.fromisoformat(_due(todo))).days > MISSED_WINDOW_DAYS:
            return False
        if deferrals.get(todo.id, 0) >= DEFER_LIMIT:
            return False
        mine = rows.get(todo.id, [])
        moves = sum(r.status == "applied" and _action_code(r) in MOVE_CODES for r in mine)
        return moves < SUGGESTED_MOVE_LIMIT and not _dismissed_too_often(mine)

    return [t for t in overdue if is_missed(t)]


def _move_patch(todo: TodoSnapshot, to: date) -> dict[str, str]:
    # 마감이 따로 있으면 함께 옮긴다 — due_date_key >= date_key 제약에 걸리지 않게.
    patch = {"date_key": to.isoformat()}
    if todo.due_date_key is not None:
        patch["due_date_key"] = to.isoformat()
    return patch


def overdue_suggestions(
    overdue: list[TodoSnapshot],
    today: date,
    t: dict[str, str],
    limit: int = MAX_OVERDUE,
) -> list[SuggestionCandidate]:
    """오늘로 / 내일로. 어떤 일을 낼지는 부르는 쪽이 `missed_todos` 로 먼저 거른다."""
    tomorrow = today + timedelta(days=1)
    out: list[SuggestionCandidate] = []
    for todo in overdue[:limit]:
        due = _due(todo)
        late_days = (today - date.fromisoformat(due)).days
        out.append(
            SuggestionCandidate(
                kind="overdue",
                todo_id=todo.id,
                title=todo.title,
                reason=t["overdue_reason"].format(md=_md(due)),
                actions=(
                    SuggestionAction(t["to_today"], _move_patch(todo, today), "to_today"),
                    SuggestionAction(t["to_tomorrow"], _move_patch(todo, tomorrow), "to_tomorrow"),
                ),
                reason_code="overdue",
                urgency=1.0
                + min(max(late_days, 0), MISSED_WINDOW_DAYS) / MISSED_WINDOW_DAYS,
                tag=todo.tag,
            )
        )
    return out


def schedule_overdue(
    candidates: list[SuggestionCandidate],
    todos: dict[str, TodoSnapshot],
    busy: list[tuple[datetime, datetime]],
    work_start: datetime,
    work_end: datetime,
    default_minutes: int,
    tz_name: str,
    t: dict[str, str],
    now: datetime,
    model: BehaviorModel,
) -> list[SuggestionCandidate]:
    """평소 하던 시간대를 배웠으면 놓친 할 일(최대 `MAX_OVERDUE_SLOT`)에 오늘의 빈 칸을 붙인다.

    `busy` = 오늘의 시간 있는 할 일과 빈 칸 추천이 먼저 가져간 칸. 칸·길이 규칙은 free_slot 과 같고,
    이미 시간이 있던 일은 그 길이를 지킨다.
    """
    taken = list(busy)
    out: list[SuggestionCandidate] = []
    placed = 0
    for c in candidates:
        profile = hour_profile(model, c.tag)
        if placed >= MAX_OVERDUE_SLOT or profile is None:
            out.append(c)
            continue
        todo = todos[c.todo_id]
        if todo.start_time is not None and todo.end_time is not None:
            length = todo.end_time - todo.start_time
        else:
            length = timedelta(minutes=estimate_minutes(model, c.tag, default_minutes)[0])
        found = _usual_slot(work_start, work_end, taken, length, profile[0], now)
        if found is None:
            out.append(c)
            continue
        taken.append(found)
        placed += 1
        start, end = found
        local_start = start.astimezone(work_start.tzinfo)
        local_end = end.astimezone(work_start.tzinfo)
        reason, reason_code = c.reason, c.reason_code
        if is_usual_hour(profile[0], local_start.hour):
            due = _due(todo)
            usual = t["usual_time"].format(hour=local_start.hour)
            reason = f"{t['missed_usual'].format(md=_md(due))} · {usual}"
            reason_code = "overdue_usual_time"
        today_patch = c.actions[0].patch  # to_today — 날짜(와 마감)를 오늘로
        schedule = SuggestionAction(
            t["free_label"].format(
                start=local_start.strftime("%H:%M"), end=local_end.strftime("%H:%M")
            ),
            {
                **today_patch,
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "timezone": tz_name,
            },
            "schedule",
        )
        out.append(
            replace(
                c,
                slot=found,
                actions=(schedule, *c.actions),
                reason=reason,
                reason_code=reason_code,
                learned=True,
            )
        )
    return out


def _usual_slot(
    work_start: datetime,
    work_end: datetime,
    busy: list[tuple[datetime, datetime]],
    length: timedelta,
    probs: list[float],
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """일하는 시간 안, 지금 이후의 빈 칸 중 평소 하던 시간대에 가장 가까운 것(UTC)."""
    tz = work_start.tzinfo

    def score(a: datetime, b: datetime) -> float:
        return slot_score(probs, a.astimezone(tz), b.astimezone(tz))

    return best_free_slot(
        work_start.astimezone(UTC),
        work_end.astimezone(UTC),
        busy,
        length,
        not_before=now.astimezone(UTC),
        score=score,
    )


# ── 습관 ───────────────────────────────────────────────────────────────────


def normalize_title(title: str) -> str:
    return " ".join(title.split()).casefold()


def habit_key(title: str) -> str:
    """`ai_suggestions.todo_id` 에 넣는 습관의 정체성 — 정규화한 제목의 해시."""
    return "habit:" + hashlib.sha256(normalize_title(title).encode()).hexdigest()[:32]


def _done_on_habit_days(days: set[date], today: date) -> str | None:
    """이유 코드 대신 문구 열쇠 — 조건에 안 맞으면 None."""
    same = [d for d in days if d.weekday() == today.weekday()]
    if len(same) >= HABIT_WEEKDAY_COUNT and (today - max(same)).days <= HABIT_WEEKDAY_RECENT_DAYS:
        return "habit_weekday"
    recent = sum((today - d).days <= HABIT_RECENT_WINDOW_DAYS for d in days)
    return "habit_recent" if recent >= HABIT_RECENT_COUNT else None


def _nearest_free_slot(
    target: datetime,
    busy: list[tuple[datetime, datetime]],
    length: timedelta,
    now: datetime,
    day_end: datetime,
) -> tuple[datetime, datetime] | None:
    """target 앞뒤 `HABIT_SLOT_RANGE` 에서 가장 가까운 빈 칸(같으면 이른 것). UTC 로 계산."""
    steps = int(HABIT_SLOT_RANGE / _SLOT_GRANULARITY)
    for i in range(steps + 1):
        for sign in (-1, 1) if i else (1,):
            start = target + sign * i * _SLOT_GRANULARITY
            end = start + length
            if start < now or end > day_end:
                continue
            if not any(b[0] < end and start < b[1] for b in busy):
                return start, end
    return None


def habit_suggestions(
    past: list[TodoSnapshot],
    today_titles: Iterable[str],
    history: list[Suggestion],
    today_rows: list[Suggestion],
    busy: list[tuple[datetime, datetime]],
    now: datetime,
    default_minutes: int,
    tz_name: str,
    t: dict[str, str],
) -> list[SuggestionCandidate]:
    """`past` = 최근 `HABIT_HISTORY_DAYS` 일의 할 일, `now` = 사용자 tz 의 지금.

    `today_titles` = 오늘의 할 일과 놓친 할 일로 이미 추천하는 제목. `today_rows` 는 오늘의 추천 행
    — 넘기거나 적용한 습관도 하루 `MAX_HABIT` 개에 센다(하나를 넘겼다고 다음 것이 채우지 않게).
    """
    tz: tzinfo = now.tzinfo  # type: ignore[assignment]
    today = now.date()
    checked = [
        (x.id, x.completed_at)
        for x in past
        if x.status == "done" and x.start_time is None and x.completed_at
    ]
    bulk = bulk_checked(checked)

    def clock(todo: TodoSnapshot) -> datetime | None:
        """한 시각 — 정해 둔 시작, 없으면 그날 바로 체크한 시각. 몰아서·나중에 체크했으면 모른다."""
        if todo.start_time is not None:
            return todo.start_time.astimezone(tz)
        if todo.completed_at is None or todo.id in bulk:
            return None
        at = todo.completed_at.astimezone(tz)
        return at if at.date().isoformat() == todo.date_key else None

    groups: dict[str, list[TodoSnapshot]] = {}
    for todo in past:
        age = (today - date.fromisoformat(todo.date_key)).days
        if (
            todo.status == "done"
            and not todo.recurring
            and todo.origin != "google_invite"
            and 0 < age <= HABIT_HISTORY_DAYS
            and normalize_title(todo.title)
        ):
            groups.setdefault(habit_key(todo.title), []).append(todo)

    closed = [r for r in today_rows if r.kind == "habit" and r.status != "shown"]
    skip = {habit_key(title) for title in today_titles} | {r.todo_id for r in closed}
    rows: dict[str, list[Suggestion]] = {}
    for r in history:
        if r.kind == "habit":
            rows.setdefault(r.todo_id, []).append(r)

    found: list[tuple[int, str, str, list[TodoSnapshot]]] = []
    for key, items in groups.items():
        if key in skip or _dismissed_too_often(rows.get(key, [])):
            continue
        days = {date.fromisoformat(x.date_key) for x in items}
        why = _done_on_habit_days(days, today)
        if why is not None:
            found.append((-len(days), key, why, items))

    out: list[SuggestionCandidate] = []
    taken = list(busy)
    day_end = datetime.combine(today + timedelta(days=1), time(), tz).astimezone(UTC)
    for _, key, why, items in sorted(found, key=lambda x: x[:2]):
        if len(out) >= MAX_HABIT - len(closed):
            break
        clocks = [at for x in items if (at := clock(x))]
        if not clocks:
            continue
        step = _SLOT_GRANULARITY.seconds // 60
        minute = round(median(c.hour * 60 + c.minute for c in clocks) / step) * step
        lengths = [
            int((x.end_time - x.start_time).total_seconds() // 60)  # type: ignore[operator]
            for x in items
            if x.is_timed
        ]
        minutes = int(median(lengths)) if lengths else default_minutes
        target = datetime.combine(today, time(), tz) + timedelta(minutes=minute)
        slot = _nearest_free_slot(
            target.astimezone(UTC),
            taken,
            timedelta(minutes=max(minutes, 1)),
            now.astimezone(UTC),
            day_end,
        )
        if slot is None:
            continue
        taken.append(slot)
        never = datetime.min.replace(tzinfo=UTC)
        latest = max(items, key=lambda x: (x.date_key, x.completed_at or never))
        title = latest.title.strip()
        local_start, local_end = slot[0].astimezone(tz), slot[1].astimezone(tz)
        out.append(
            SuggestionCandidate(
                kind="habit",
                todo_id=key,
                title=title,
                reason=t[why].format(weekday=t["weekdays"].split(",")[today.weekday()]),
                slot=slot,
                actions=(
                    SuggestionAction(
                        t["add_label"].format(
                            start=local_start.strftime("%H:%M"), end=local_end.strftime("%H:%M")
                        ),
                        {
                            "title": title,
                            "date_key": today.isoformat(),
                            "start_time": slot[0].isoformat(),
                            "end_time": slot[1].isoformat(),
                            "timezone": tz_name,
                            "tags": list(latest.tags),
                        },
                        "add",
                    ),
                ),
                reason_code="habit",
                learned=True,
                tag=latest.tag,
                # 오염된 제안에서 온 제목이면 새 할 일에도 출처를 남긴다(세탁 방지).
                origin=latest.origin if latest.origin.startswith("ai_") else None,
            )
        )
    return out


# ── 빈 칸 ─────────────────────────────────────────────────────────────────


def _ceil(dt: datetime, step: timedelta) -> datetime:
    epoch = datetime(2000, 1, 1, tzinfo=dt.tzinfo)
    remainder = (dt - epoch) % step
    return dt if not remainder else dt + (step - remainder)


def find_free_slots(
    work_start: datetime,
    work_end: datetime,
    busy: list[tuple[datetime, datetime]],
    length: timedelta,
    count: int,
    not_before: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    """일하는 시간 안에서 busy 와 겹치지 않는 길이 `length` 의 칸을 앞에서부터 count 개.

    찾은 칸은 다음 칸 계산에서 busy 로 친다(같은 칸에 두 일이 들어가지 않게).
    """
    cursor = _ceil(max(work_start, not_before or work_start), _SLOT_GRANULARITY)
    taken = sorted(busy)
    slots: list[tuple[datetime, datetime]] = []
    while len(slots) < count and cursor + length <= work_end:
        end = cursor + length
        clash = next((b for b in taken if b[0] < end and cursor < b[1]), None)
        if clash is not None:
            cursor = _ceil(clash[1], _SLOT_GRANULARITY)
            continue
        slots.append((cursor, end))
        taken = sorted([*taken, (cursor, end)])
        cursor = end
    return slots


def best_free_slot(
    work_start: datetime,
    work_end: datetime,
    busy: list[tuple[datetime, datetime]],
    length: timedelta,
    not_before: datetime | None = None,
    score: Callable[[datetime, datetime], float] | None = None,
    step: timedelta = _SLOT_GRANULARITY,
) -> tuple[datetime, datetime] | None:
    """busy 와 겹치지 않는 길이 `length` 칸 중 score 가 가장 큰 것(같으면 이른 것).

    score 가 없으면 가장 이른 칸 — `find_free_slots` 의 한 칸과 같다.
    """
    cursor = _ceil(max(work_start, not_before or work_start), step)
    best: tuple[datetime, datetime] | None = None
    best_score = float("-inf")
    while cursor + length <= work_end:
        end = cursor + length
        if not any(b[0] < end and cursor < b[1] for b in busy):
            if score is None:
                return cursor, end
            value = score(cursor, end)
            if value > best_score:
                best, best_score = (cursor, end), value
        cursor += step
    return best


def free_slot_suggestions(
    todos: list[TodoSnapshot],
    work_start: datetime,
    work_end: datetime,
    default_minutes: int,
    tz_name: str,
    t: dict[str, str],
    now: datetime | None = None,
    model: BehaviorModel | None = None,
    until: datetime | None = None,
) -> list[SuggestionCandidate]:
    """그날의 시간 없는 할 일을 일하는 시간 안 빈 칸에 넣자고 한다. 시간 있는 할 일이 busy.

    할 일마다 차례로 한 칸씩 — 찾은 칸은 다음 할 일의 busy 가 된다. `model` 이 있으면 길이는
    태그별 추정, 칸은 평소 하던 시간대 쪽(증거가 충분할 때만).

    `until`(메신저)을 주면 지금부터 until 까지의 빈 구간 하나에 넣는다 — 길이가 남은 시간보다 길면
    줄이고, 한 번에 하나만 보여 주므로 후보끼리 칸을 나눠 갖지 않는다.
    """
    tz = work_start.tzinfo
    # 칸 계산은 UTC 로 — 같은 ZoneInfo 끼리의 덧셈은 벽시계 기준이라
    # 서머타임 전환일에 길이가 틀어진다.
    busy: list[tuple[datetime, datetime]] = [
        (x.start_time, x.end_time)  # type: ignore[misc]
        for x in todos
        if x.is_timed
    ]
    candidates = [x for x in todos if x.is_open and x.start_time is None]
    out: list[SuggestionCandidate] = []
    step, not_before = _SLOT_GRANULARITY, now
    if until is not None:
        # 시작은 지금보다 **뒤**의 5분 경계 — 정각에 돌아도 누를 시간이 남게.
        step = _GAP_GRANULARITY
        not_before = now + timedelta(microseconds=1) if now else None
    for todo in candidates:
        if len(out) >= MAX_FREE_SLOT:
            break
        minutes, length_learned = (
            estimate_minutes(model, todo.tag, default_minutes)
            if model is not None
            else (default_minutes, False)
        )
        length = timedelta(minutes=minutes)
        if until is not None:
            work_end = min(work_end, until)
            first = _ceil(max(work_start, not_before or work_start).astimezone(UTC), step)
            length = min(length, work_end.astimezone(UTC) - first)
            if length <= timedelta(0):
                break
        profile = hour_profile(model, todo.tag) if model is not None else None
        score: Callable[[datetime, datetime], float] | None = None
        if profile is not None:
            probs = profile[0]

            def _score(a: datetime, b: datetime, probs: list[float] = probs) -> float:
                return slot_score(probs, a.astimezone(tz), b.astimezone(tz))

            score = _score

        found = best_free_slot(
            work_start.astimezone(UTC),
            work_end.astimezone(UTC),
            busy,
            length,
            not_before=not_before.astimezone(UTC) if not_before else None,
            score=score,
            step=step,
        )
        if found is None:
            continue
        start, end = found
        if until is None:
            busy.append(found)
        local_start, local_end = start.astimezone(tz), end.astimezone(tz)

        reason, reason_code = t["free_reason"], "free_slot"
        if profile is not None and is_usual_hour(profile[0], local_start.hour):
            reason = t["usual_time"].format(hour=local_start.hour)
            reason_code = "free_slot_usual_time"
        if length_learned:
            length_text = t["usual_length"].format(minutes=minutes)
            if reason_code == "free_slot":
                reason, reason_code = length_text, "free_slot_usual_length"
            else:
                reason = f"{reason} · {length_text}"
        out.append(
            SuggestionCandidate(
                kind="free_slot",
                todo_id=todo.id,
                title=todo.title,
                reason=reason,
                slot=(start, end),
                actions=(
                    SuggestionAction(
                        t["free_label"].format(
                            start=local_start.strftime("%H:%M"), end=local_end.strftime("%H:%M")
                        ),
                        {
                            "start_time": start.isoformat(),
                            "end_time": end.isoformat(),
                            "timezone": tz_name,
                        },
                        "schedule",
                    ),
                ),
                reason_code=reason_code,
                # 학습한 시간대로 칸을 골랐으면 '평소 시간' 문구가 아니어도 학습값이다.
                learned=profile is not None or length_learned,
                tag=todo.tag,
            )
        )
    return out


# ── 커밋과 맞는 할 일 ──────────────────────────────────────────────────────

_WORD = re.compile(r"\w{2,}", re.UNICODE)


def _tokens(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)}


def commit_match_suggestions(
    todos: list[TodoSnapshot], commit_messages: list[str], t: dict[str, str]
) -> list[SuggestionCandidate]:
    """제목 낱말 두 개 이상이 한 커밋 메시지에 있거나,
    네 글자 이상 제목이 메시지에 통째로 있으면."""
    out: list[SuggestionCandidate] = []
    for todo in todos:
        if not todo.is_open or len(out) >= MAX_COMMIT_MATCH:
            continue
        title_tokens = _tokens(todo.title)
        for message in commit_messages:
            shared = title_tokens & _tokens(message)
            whole = len(todo.title.strip()) >= 4 and todo.title.strip().lower() in message.lower()
            if len(shared) >= 2 or whole:
                out.append(
                    SuggestionCandidate(
                        kind="commit_match",
                        todo_id=todo.id,
                        title=todo.title,
                        reason=t["commit_reason"].format(message=message[:40]),
                        actions=(
                            SuggestionAction(t["mark_done"], {"status": "done"}, "mark_done"),
                        ),
                        reason_code="commit_match",
                        tag=todo.tag,
                    )
                )
                break
    return out
