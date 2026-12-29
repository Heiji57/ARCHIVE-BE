"""이벤트 → 행동 통계(BehaviorModel). 순수 함수 — 같은 이벤트면 같은 모델.

무게는 30일 반감기(`0.5 ** (경과일 / 30)`) — 생활 패턴이 바뀌면 따라간다.

받아들임(A)은 추천마다 **마지막 반응 하나**로 센다(적용 → 되돌림 → 다시 적용이면 적용 한 번).

| 마지막 반응 | 받아들임(A) 에 더하는 것 |
|---|---|
| 적용 | pos +1 |
| 적용하고 그날 끝냄 | pos +1 더(합 +2) |
| 되돌림 | 적용은 없던 일(버튼 무게·끝냄 보너스 포함) + **적용한 상황 팔**에 neg +0.5 |
| 넘김 | neg +0.5 (이유: 필요 없음 1, 지금 아님·시간이 안 맞음 0.25) |
| 보였는데 그날 아무 반응 없음 | neg +0.1 — 추천마다 한 번, 마지막이 숨김이면 빼고 |

묶음 적용·되돌리기(`data.batch`)는 한 번 누른 것이라 묶음 전체를 **반응 1건**으로 센다 — 무게는
건수로 나눈다.

되돌림을 이유 없는 넘김만큼만 세는 것은 잘못 누르고 바로 되돌린 것일 수도 있어서다.

`cutoff`(지금 시간대의 시작)를 주면 추천 반응은 그 전 것만 받아들임·버튼 순서·반응 수에 쓰고
무게도 그 시각 기준으로 잰다 — 같은 시간대 안에서는 하나를 적용·넘겨 통계를 다시 계산해도 남은
추천의 뽑힌 값이 같다(다음 시간대부터 배운다).

시간대(B)는 끝낸 시각(무게 1)과 시작 시각을 직접 정하거나 옮긴 것(무게 2). 시각 없는 할 일은
체크한 때를 끝낸 시각으로 보되, 여러 개를 몰아서 체크했거나(`bulk_checked`) 지난 날짜의 일이면
(기록에 hour 가 없다) 언제 했는지 모르므로 뺀다 — 밤에 회고를 쓰며 정리한 시각이 "평소 시간" 이 되지
않게. 길이(C)는 시간 있는
할 일을 끝냈거나 시간을 정했을 때의 길이(분). 둘 다 **사용자가 정한 값만** — 추천·제안 적용
(`source`)이 정한 시각·길이와, 앱이 정한 시각을 사용자가 안 바꾼 채 끝낸 것은 앱이 고른 값이라
빼고(스스로 강화하지 않게), 사용자가 그 뒤 직접 옮기면 다시 센다. 미룸(D)은 최근 30일 사용자가
직접 날짜를 뒤로 옮긴 횟수 — 적용으로 옮긴 것은 빼고, 되돌린 적용의 기록은 되돌릴 때 지워진다.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.ai.domain.models.learning import (
    HALF_LIFE_DAYS,
    Arm,
    BehaviorEvent,
    BehaviorModel,
    LearningMetrics,
)

_DISMISS_WEIGHT = {"not_needed": 1.0, "not_now": 0.25, "wrong_time": 0.25}
_DEFAULT_DISMISS_WEIGHT = 0.5
_UNDO_WEIGHT = 0.5
_IGNORED_WEIGHT = 0.1
_RETIMED_HOUR_WEIGHT = 2.0
_DEFER_WINDOW_DAYS = 30
_MAX_MINUTES_SAMPLES = 50
_BULK_GAP = timedelta(minutes=1)
_REACTIONS = ("sugg_applied", "sugg_dismissed", "sugg_undone")


def weight(at: datetime, now: datetime) -> float:
    age_days = max((now - at).total_seconds() / 86400, 0.0)
    return float(0.5 ** (age_days / HALF_LIFE_DAYS))


def bulk_checked(checked: list[tuple[str, datetime]]) -> set[str]:
    """몰아서 체크한 할 일 id — 다른 할 일과 1분 안에 이어서 체크한 것."""
    ordered = sorted(checked, key=lambda x: x[1])
    out: set[str] = set()
    for (a, at), (b, bt) in zip(ordered, ordered[1:], strict=False):
        if a != b and bt - at <= _BULK_GAP:
            out |= {a, b}
    return out


def arm_keys(kind: str, ctx: dict[str, str] | None) -> list[str]:
    """종류 전체 팔과 상황(평일·주말 × 시간대) 팔."""
    keys = [kind]
    if ctx and ctx.get("wk") and ctx.get("dp"):
        keys.append(f"{kind}|{ctx['wk']}|{ctx['dp']}")
    return keys


def _tags(tag: str | None) -> list[str]:
    return ["*", tag] if tag else ["*"]


@dataclass(frozen=True)
class _Reaction:
    """추천 하나의 마지막 반응. 되돌림이면 `undid` = 되돌린 적용(그 상황 팔에 벌점)."""

    last: BehaviorEvent
    undid: BehaviorEvent | None = None


def _net_reactions(events: list[BehaviorEvent]) -> dict[str, _Reaction]:
    """추천 id → 마지막 반응. `events` 는 오래된 순."""
    out: dict[str, _Reaction] = {}
    for e in events:
        if e.type not in _REACTIONS:
            continue
        sid = str(e.data.get("suggestion_id"))
        if e.type == "sugg_undone":
            prev = out.get(sid)
            applied = prev.last if prev and prev.last.type == "sugg_applied" else None
            out[sid] = _Reaction(e, applied)
        else:
            out[sid] = _Reaction(e)
    return out


def _batch_key(e: BehaviorEvent) -> tuple[str, str] | None:
    batch = e.data.get("batch")
    return (e.type, str(batch)) if batch else None


def build_model(
    events: list[BehaviorEvent], now: datetime, today: date, cutoff: datetime | None = None
) -> BehaviorModel:
    """`today` 는 사용자 tz 오늘 — 그 전날까지 보였는데 반응 없는 추천을 '무시'로 센다.

    `cutoff` 는 지금 시간대의 시작(모듈 설명).
    """
    m = BehaviorModel()
    ref = cutoff or now
    ordered = sorted(events, key=lambda x: x.created_at)
    settled = [e for e in ordered if cutoff is None or e.created_at < cutoff]
    done_at = _done_times(settled)
    net = _net_reactions(settled)
    # 추천마다 마지막 보임·숨김 — 마지막이 숨김이면 사용자가 볼 수 없었으니 '무시'로 세지 않는다.
    last_seen: dict[str, BehaviorEvent] = {}
    for e in settled:
        if e.type in ("sugg_shown", "sugg_hidden"):
            last_seen[str(e.data.get("suggestion_id"))] = e

    def arms(e: BehaviorEvent) -> list[Arm]:
        keys = arm_keys(str(e.data.get("kind")), e.data.get("ctx"))
        return [m.accept.setdefault(k, Arm()) for k in keys]

    def add_hour(tag: str | None, hour: object, w: float) -> None:
        if not isinstance(hour, int) or not 0 <= hour < 24:
            return
        for key in _tags(tag):
            m.hours.setdefault(key, [0.0] * 24)[hour] += w

    def add_minutes(tag: str | None, minutes: object) -> None:
        if not isinstance(minutes, int) or minutes <= 0:
            return
        for key in _tags(tag):
            samples = m.minutes.setdefault(key, [])
            samples.append(minutes)
            del samples[:-_MAX_MINUTES_SAMPLES]

    sizes = Counter(key for r in net.values() if (key := _batch_key(r.last)))
    m.reactions = len(sizes) + sum(_batch_key(r.last) is None for r in net.values())
    for r in net.values():
        e, d = r.last, r.last.data
        key = _batch_key(e)
        w = weight(e.created_at, ref) / (sizes[key] if key else 1)
        if e.type == "sugg_applied":
            bonus = w if _done_after(e, done_at) else 0.0
            for arm in arms(e):
                arm.pos += w + bonus
            code = d.get("action")
            if code:
                prefs = m.actions.setdefault(str(d.get("kind")), {})
                prefs[str(code)] = prefs.get(str(code), 0.0) + w
        elif e.type == "sugg_dismissed":
            penalty = _DISMISS_WEIGHT.get(str(d.get("reason")), _DEFAULT_DISMISS_WEIGHT) * w
            for arm in arms(e):
                arm.neg += penalty
        else:  # 되돌림 — 적용은 세지 않고, 적용한 상황 팔에(적용 기록이 없으면 되돌린 상황)
            for arm in arms(r.undid or e):
                arm.neg += _UNDO_WEIGHT * w

    bulk = bulk_checked(
        [(e.todo_id, e.created_at) for e in ordered if _checked_untimed(e) and e.todo_id]
    )
    app_timed: set[str] = set()  # 앱이 정한 시각을 사용자가 아직 안 바꾼 할 일
    for e in ordered:
        w = weight(e.created_at, ref)
        d = e.data
        if e.type == "todo_retimed":
            if d.get("source"):
                if e.todo_id:
                    app_timed.add(e.todo_id)
                continue
            app_timed.discard(e.todo_id or "")
            add_hour(d.get("tag"), d.get("hour"), _RETIMED_HOUR_WEIGHT * w)
            add_minutes(d.get("tag"), d.get("minutes"))
        elif e.type == "todo_done":
            # app_time = 되돌린 적용이 정한 시각 그대로 끝낸 것(그 적용 기록은 지워졌다).
            if d.get("source") or d.get("app_time") or (e.todo_id or "") in app_timed:
                continue
            if not (_checked_untimed(e) and e.todo_id in bulk):
                add_hour(d.get("tag"), d.get("hour"), w)
            add_minutes(d.get("tag"), d.get("minutes"))
        elif e.type == "todo_moved" and e.todo_id and not d.get("source"):
            recent = (now - e.created_at).days < _DEFER_WINDOW_DAYS
            if recent and str(d.get("to", "")) > str(d.get("from", "")):
                m.deferrals[e.todo_id] = m.deferrals.get(e.todo_id, 0) + 1
    for sid, e in last_seen.items():
        day = e.data.get("day")
        if e.type == "sugg_shown" and sid not in net and day and str(day) < today.isoformat():
            for arm in arms(e):
                arm.neg += _IGNORED_WEIGHT * weight(e.created_at, ref)
    return m


def _checked_untimed(e: BehaviorEvent) -> bool:
    """시각 없는 할 일을 직접 끝냄 — 기록의 hour 가 체크한 시각이다."""
    return e.type == "todo_done" and not e.data.get("minutes") and not e.data.get("source")


def _done_times(events: list[BehaviorEvent]) -> dict[tuple[str, str], list[datetime]]:
    """(할 일 id, 사용자 tz 날짜) → 끝낸 시각들."""
    out: dict[tuple[str, str], list[datetime]] = {}
    for e in events:
        if e.type == "todo_done" and e.todo_id and e.data.get("day"):
            out.setdefault((e.todo_id, str(e.data["day"])), []).append(e.created_at)
    return out


def _done_after(applied: BehaviorEvent, done_at: dict[tuple[str, str], list[datetime]]) -> bool:
    """적용 **뒤에** 그날 끝냈는지. '끝냄으로'(mark_done) 적용은 적용하면서 끝내므로(같은 요청에서
    끝냄 기록이 먼저 남는다) 세지 않는다 — 적용 자체가 보상이다."""
    key = (str(applied.data.get("todo_id")), str(applied.data.get("day")))
    return any(t > applied.created_at for t in done_at.get(key, []))


def learning_metrics(
    events: list[BehaviorEvent], enabled: bool, ready: bool
) -> LearningMetrics:
    """주어진 기간(호출부가 30일로 자름)의 반응 수 — 추천마다 마지막 반응 하나로 센다.

    적용 → 되돌림이면 '되돌림' 하나, 다시 적용하면 '적용' 하나. 반응한 추천은 보인 것으로 센다
    (보임 기록이 기간 밖이어도 적용률이 1 을 넘지 않게). 적용 후 그날 끝냄은 할 일·날짜로 맞춘다.
    """
    ordered = sorted(events, key=lambda x: x.created_at)
    done_at = _done_times(ordered)
    net = _net_reactions(ordered)
    # 숨겼다 다시 보이면 sugg_shown 이 또 남는다 — 추천 수로 센다
    shown = {str(e.data.get("suggestion_id")) for e in ordered if e.type == "sugg_shown"}
    last = [r.last for r in net.values()]
    applied = [e for e in last if e.type == "sugg_applied"]
    return LearningMetrics(
        enabled=enabled,
        ready=ready,
        shown=len(shown | set(net)),
        applied=len(applied),
        dismissed=sum(e.type == "sugg_dismissed" for e in last),
        undone=sum(e.type == "sugg_undone" for e in last),
        done_after_apply=sum(_done_after(e, done_at) for e in applied),
    )
