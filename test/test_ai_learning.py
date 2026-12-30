"""AI 행동 학습 — 기록 → 통계 → 추천 순서·빈 칸·길이·내려놓기.

순수 함수(통계 계산, 톰슨 샘플링 순위, 빈 칸 고르기)와 실제 DB 위 흐름(추천 보임·적용·넘김 기록,
할 일 수정 알림, 옛 내려놓기 행 → 되돌리면 되살림, 학습 끄기·지우기, 효과 지표)을 본다.
"""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ai_suggestions import _svc  # 같은 배선(학습 포함)을 쓴다

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.application.services.learning import LearningService, cache_key, event_context
from app.ai.application.use_cases.ai_settings import AiSettingsUseCase
from app.ai.application.use_cases.suggestions import (
    ApplySuggestionUseCase,
    DismissSuggestionUseCase,
    GetSuggestionsUseCase,
    UndoSuggestionUseCase,
)
from app.ai.domain.exceptions.exceptions import (
    AiSuggestionActionInvalidException,
    AiSuggestionNotFoundException,
)
from app.ai.domain.models.learning import (
    MIN_EVENTS_TO_RANK,
    Arm,
    BehaviorEvent,
    BehaviorModel,
)
from app.ai.domain.models.snapshots import TodoSnapshot
from app.ai.domain.models.suggestion import Suggestion, SuggestionAction, SuggestionCandidate
from app.ai.domain.services.behavior_model import build_model, learning_metrics
from app.ai.domain.services.suggestion_ranker import (
    accept_params,
    context_of,
    estimate_minutes,
    hour_profile,
    rank,
    rank_seed,
    slot_start,
)
from app.ai.domain.services.suggestion_rules import (
    find_free_slots,
    free_slot_suggestions,
    missed_todos,
    overdue_suggestions,
    texts,
)
from app.ai.infrastructure.persistence.repositories.ai_settings_repo import AiSettingsRepository
from app.ai.infrastructure.persistence.repositories.learning_repo import BehaviorRepository
from app.ai.infrastructure.persistence.repositories.suggestion_repo import SuggestionRepository
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository

_SEOUL = ZoneInfo("Asia/Seoul")
_T = texts("ko")
_NOW = datetime(2026, 11, 16, 1, 0, tzinfo=UTC)  # KST 10:00 월요일
_TODAY = date(2026, 11, 16)
_LOCAL_NOW = _NOW.astimezone(_SEOUL)


def _ev(type_, days_ago=0.0, tid=None, **data):
    """tid = 이벤트의 할 일 id. data 의 todo_id(적용 결과 할 일)와 따로."""
    return BehaviorEvent(
        type=type_, created_at=_NOW - timedelta(days=days_ago), todo_id=tid, data=data
    )


_CTX = {"wk": "weekday", "dp": "morning"}


# ── 통계 ──────────────────────────────────────────────────────────────────────


def test_rewards_and_decay():
    events = [
        _ev("sugg_shown", suggestion_id="s1", kind="overdue", day="2026-11-16", ctx=_CTX),
        _ev("sugg_applied", suggestion_id="s1", kind="overdue", action="to_tomorrow",
            todo_id="t1", day="2026-11-16", ctx=_CTX),
        _ev("todo_done", -0.01, tid="t1", hour=10, day="2026-11-16"),  # 적용 뒤 그날 끝냄 → +1 더
        _ev("sugg_dismissed", 30, suggestion_id="s2", kind="free_slot", reason="not_needed",
            day="2026-10-17", ctx=_CTX),
        _ev("sugg_shown", 2, suggestion_id="s3", kind="commit_match", day="2026-11-14", ctx=_CTX),
        _ev("sugg_shown", suggestion_id="s4", kind="commit_match", day="2026-11-16", ctx=_CTX),
    ]
    m = build_model(events, _NOW, _TODAY)
    assert m.accept["overdue"].pos == pytest.approx(2.0)
    assert m.actions["overdue"] == {"to_tomorrow": pytest.approx(1.0)}
    # 30일 전 '필요 없음' 넘김 = 1 × 반감
    assert m.accept["free_slot|weekday|morning"].neg == pytest.approx(0.5, rel=1e-3)
    # 그저께 보이고 반응 없음 → 무시(0.1 × 감쇠). 오늘 보인 것은 아직 무시가 아니다.
    assert m.accept["commit_match"].neg == pytest.approx(0.1 * 0.5 ** (2 / 30), rel=1e-3)
    assert m.reactions == 2


def test_mark_done_apply_is_not_done_after_apply():
    """'끝냄으로' 는 적용하면서 끝낸다 — 끝냄 기록이 같은 요청에서 먼저 남아도 보너스가 아니다."""
    events = [
        _ev("todo_done", tid="t1", hour=10, day="2026-11-16"),
        _ev("sugg_applied", suggestion_id="s1", kind="commit_match", action="mark_done",
            todo_id="t1", day="2026-11-16", ctx=_CTX),
    ]
    assert build_model(events, _NOW, _TODAY).accept["commit_match"].pos == pytest.approx(1.0)


def test_undo_cancels_apply_and_counts_mildly_against():
    events = [
        _ev("sugg_applied", suggestion_id="s1", kind="free_slot", action="schedule",
            todo_id="t1", day="2026-11-16", ctx=_CTX),
        _ev("sugg_undone", suggestion_id="s1", kind="free_slot", day="2026-11-16", ctx=_CTX),
    ]
    m = build_model(events, _NOW, _TODAY)
    arm = m.accept["free_slot"]
    assert (arm.pos, arm.neg) == (pytest.approx(0.0), pytest.approx(0.5))
    assert m.actions == {} and m.reactions == 1  # 적용은 없던 일, 반응은 하나


def test_undo_cancels_its_own_apply_across_dayparts():
    """11:50 에 적용하고 12:10 에 되돌림 — 적용한 상황(오전) 팔에서 지우고, 버튼 무게·끝냄 보너스도
    남지 않는다(오후 팔은 건드리지 않음)."""
    am, pm = {"wk": "weekday", "dp": "morning"}, {"wk": "weekday", "dp": "afternoon"}
    now = datetime(2026, 11, 16, 3, 10, tzinfo=UTC)  # KST 12:10
    events = [
        BehaviorEvent("sugg_applied", now - timedelta(minutes=20), "t1", {
            "suggestion_id": "s1", "kind": "overdue", "action": "to_today", "todo_id": "t1",
            "day": "2026-11-16", "ctx": am}),
        BehaviorEvent("todo_done", now - timedelta(minutes=10), "t1",
                      {"hour": 12, "day": "2026-11-16"}),  # 적용 뒤 끝냄(보너스 후보)
        BehaviorEvent("sugg_undone", now, "t1", {
            "suggestion_id": "s1", "kind": "overdue", "day": "2026-11-16", "ctx": pm}),
    ]
    m = build_model(events, now, _TODAY)
    morning = m.accept["overdue|weekday|morning"]
    assert morning.pos == pytest.approx(0.0) and morning.neg == pytest.approx(0.5)
    assert "overdue|weekday|afternoon" not in m.accept
    assert m.accept["overdue"].pos == pytest.approx(0.0)
    assert m.actions.get("overdue", {}).get("to_today", 0.0) == 0.0


def test_reapply_after_undo_counts_once():
    events = [
        _ev("sugg_applied", 0.02, suggestion_id="s1", kind="overdue", action="to_today",
            todo_id="t1", day="2026-11-16", ctx=_CTX),
        _ev("sugg_undone", 0.01, suggestion_id="s1", kind="overdue", day="2026-11-16", ctx=_CTX),
        _ev("sugg_applied", suggestion_id="s1", kind="overdue", action="to_tomorrow",
            todo_id="t1", day="2026-11-16", ctx=_CTX),
    ]
    m = build_model(events, _NOW, _TODAY)
    arm = m.accept["overdue"]
    assert (arm.pos, arm.neg) == (pytest.approx(1.0, rel=1e-3), pytest.approx(0.0))
    assert set(m.actions["overdue"]) == {"to_tomorrow"} and m.reactions == 1


def test_hours_minutes_and_deferrals():
    events = [
        _ev("todo_done", tid="a", hour=15, minutes=60, tag="공부"),
        _ev("todo_retimed", tid="b", hour=15, minutes=90, tag="공부"),
        _ev("todo_moved", tid="c", **{"from": "2026-11-10", "to": "2026-11-12"}),
        _ev("todo_moved", tid="c", **{"from": "2026-11-12", "to": "2026-11-14"}),
        _ev("todo_moved", tid="c", **{"from": "2026-11-14", "to": "2026-11-13"}),  # 앞당김
        _ev("todo_moved", 40, tid="d", **{"from": "2026-10-01", "to": "2026-10-02"}),  # 오래됨
    ]
    m = build_model(events, _NOW, _TODAY)
    assert m.hours["공부"][15] == pytest.approx(3.0)  # 끝냄 1 + 시간 정함 2
    assert m.hours["*"][15] == pytest.approx(3.0)
    assert m.minutes["공부"] == [60, 90]
    assert m.deferrals == {"c": 2}


def test_bulk_checked_untimed_todos_are_not_hour_evidence():
    """밤에 몰아서 체크한 시각은 '평소 하던 시간' 이 아니다 — 시각을 정해 둔 일은 그대로 센다."""
    night = [BehaviorEvent("todo_done", _NOW + timedelta(seconds=i), f"b{i}",
                           {"hour": 22, "minutes": None, "day": "2026-11-16"}) for i in range(6)]
    assert hour_profile(build_model(night, _NOW, _TODAY), None) is None
    timed = [replace(e, data={**e.data, "hour": 15, "minutes": 30}) for e in night]
    assert build_model(timed, _NOW, _TODAY).hours["*"][15] == pytest.approx(6.0, rel=1e-2)
    apart = [replace(e, created_at=_NOW - timedelta(minutes=5 * i)) for i, e in enumerate(night)]
    assert build_model(apart, _NOW, _TODAY).hours["*"][22] == pytest.approx(6.0, rel=1e-2)


async def test_checking_a_past_untimed_todo_has_no_hour():
    repo = _FakeBehaviorRepo()
    svc = LearningService(repo, _NoSettings())  # type: ignore[arg-type]
    at = event_context(_SEOUL, _NOW)
    for day in (15, 16):
        todo = TodoSnapshot(id=f"t{day}", title="x", date_key=f"2026-11-{day}",
                            status="not-start")
        await svc.todo_changed("u", todo, replace(todo, status="done"), at)
    # 어제 일은 언제 했는지 모른다. 오늘 일은 체크한 시각을 쓴다.
    assert [e.data["hour"] for e in repo.events] == [None, at.local.hour]


def test_app_chosen_times_are_not_time_or_length_evidence():
    """앱이 고른 칸(추천·제안 적용)을 받아들인 것은 '평소 하던 시간'·'보통 길이' 증거가 아니다.

    그 할 일을 사용자가 나중에 직접 옮기면 그것은 센다."""
    events = []
    for i in range(3):
        events.append(_ev("todo_retimed", i + 1, tid=f"t{i}", hour=10, minutes=30,
                          source=f"suggestion:s{i}"))
        # 앱이 정한 시각 그대로 끝냄 — 시작 시각·길이가 앱이 고른 값이다
        events.append(_ev("todo_done", i + 0.5, tid=f"t{i}", hour=10, minutes=30,
                          day="2026-11-15"))
    events.append(_ev("todo_done", 1, tid="m1", hour=11, minutes=30, source="suggestion:s9"))
    events.append(_ev("todo_retimed", 1, tid="p1", hour=10, minutes=30, source="proposal:p1"))
    m = build_model(events, _NOW, _TODAY)
    assert sum(m.hours.get("*", [0.0])) == 0.0 and m.minutes == {}

    todos = [TodoSnapshot(id="x", title="x", status="not-start", date_key="2026-11-16")]
    [got] = free_slot_suggestions(todos, _at(9), _at(18), 30, "Asia/Seoul", _T,
                                  now=_at(6), model=m)
    assert got.reason_code == "free_slot" and not got.learned

    # 사용자가 그 할 일 시간을 직접 바꾸면(출처 없음) 그 뒤 기록은 센다
    later = [
        _ev("todo_retimed", 0.4, tid="t0", hour=15, minutes=60),
        _ev("todo_done", 0.3, tid="t0", hour=15, minutes=60, day="2026-11-16"),
    ]
    m = build_model(events + later, _NOW, _TODAY)
    assert m.hours["*"][15] == pytest.approx(3.0, rel=1e-2) and m.minutes["*"] == [60, 60]


def test_model_json_round_trip():
    m = build_model(
        [_ev("todo_done", tid="a", hour=9, minutes=30, tag="x")], _NOW, _TODAY
    )
    m.accept["overdue"] = Arm(1.5, 0.25)
    again = BehaviorModel.from_json(m.to_json())
    assert again.to_json() == m.to_json()


# ── 순위(A) ───────────────────────────────────────────────────────────────────


def _cand(kind, todo_id, urgency=1.0):
    return SuggestionCandidate(
        kind=kind, todo_id=todo_id, title=todo_id, reason="", urgency=urgency,
        actions=(SuggestionAction("a", {}, "to_today"), SuggestionAction("b", {}, "to_tomorrow")),
    )


def test_rank_waits_for_enough_reactions():
    m = BehaviorModel(accept={"overdue": Arm(0, 50)}, reactions=MIN_EVENTS_TO_RANK - 1)
    got = rank([_cand("overdue", "t1")], m, _CTX, rank_seed("u", "d", _CTX))
    assert [c.todo_id for c in got] == ["t1"] and not got[0].learned


def test_rank_hides_mostly_dismissed_kind_and_is_stable():
    m = BehaviorModel(
        accept={"commit_match": Arm(0, 40), "overdue": Arm(30, 2)},
        actions={"overdue": {"to_tomorrow": 5.0}},
        reactions=72,
    )
    cands = [_cand("commit_match", "c1"), _cand("overdue", "o1")]
    first = rank(cands, m, _CTX, rank_seed("u", "2026-11-16", _CTX))
    again = rank(cands, m, _CTX, rank_seed("u", "2026-11-16", _CTX))
    assert [c.todo_id for c in first] == [c.todo_id for c in again]  # 같은 날·시간대면 같은 순서
    assert first[0].todo_id == "o1" and first[0].learned
    assert [a.code for a in first[0].actions] == ["to_tomorrow", "to_today"]  # 자주 누른 버튼 앞
    # 거의 다 넘긴 종류도 가끔은 보인다(탐색) — 그러나 대부분 숨는다
    shown = sum(
        any(c.todo_id == "c1" for c in rank(cands, m, _CTX, rank_seed("u", f"d{i}", _CTX)))
        for i in range(200)
    )
    assert 0 < shown < 60


def test_rank_draw_does_not_depend_on_other_candidates():
    """다른 후보가 빠져도(적용·넘김) 남은 후보의 노출·뽑힌 값은 같다."""
    m = BehaviorModel(accept={"overdue": Arm(3, 3)}, reactions=72)
    cands = [_cand("overdue", f"o{i}") for i in range(6)]
    for d in range(30):
        seed = rank_seed("u", f"d{d}", _CTX)
        full = [c.todo_id for c in rank(cands, m, _CTX, seed)]
        rest = [c.todo_id for c in rank(cands[1:], m, _CTX, seed)]
        assert rest == [t for t in full if t != "o0"]


def _reacted_24():
    """반응 24건 — 빈 칸 적용 20, 지난 마감 '지금 아님' 넘김 4(모두 며칠 전, 평일 오전)."""
    out = [_ev("sugg_applied", 5, suggestion_id=f"a{i}", kind="free_slot", action="schedule",
               day="2026-11-11", ctx=_CTX) for i in range(20)]
    out += [_ev("sugg_dismissed", 3, suggestion_id=f"d{i}", kind="overdue", reason="not_now",
                day="2026-11-13", ctx=_CTX) for i in range(4)]
    return out


def test_reaction_in_current_slot_does_not_move_other_draws():
    """같은 시간대 안에서 하나를 넘겨도 남은 추천의 노출은 그대로 — 반응은 다음 시간대부터 쓴다."""
    local = _NOW.astimezone(_SEOUL)
    cut = slot_start(local)
    assert cut == datetime(2026, 11, 16, 0, 0, tzinfo=_SEOUL)
    cands = [_cand("overdue", f"todo{j}") for j in range(40)]
    seed = rank_seed("u1", "2026-11-16", _CTX)
    base = _reacted_24()
    m1 = build_model(base, _NOW, _TODAY, cutoff=cut)
    dismissed = BehaviorEvent("sugg_dismissed", _NOW + timedelta(minutes=5), None, {
        "suggestion_id": "today1", "kind": "overdue", "reason": "not_needed",
        "day": "2026-11-16", "ctx": _CTX})
    later = _NOW + timedelta(minutes=10)
    m2 = build_model([*base, dismissed], later, _TODAY, cutoff=cut)
    assert accept_params(m1, "overdue", _CTX) == accept_params(m2, "overdue", _CTX)
    k1 = [c.todo_id for c in rank(cands, m1, _CTX, seed)]
    k2 = [c.todo_id for c in rank(cands, m2, _CTX, seed)]
    assert k1 == k2 and 0 < len(k1) < 40
    # 다음 시간대(오후)에는 넘김이 반영된다
    pm = datetime(2026, 11, 16, 13, 0, tzinfo=_SEOUL)
    m3 = build_model([*base, dismissed], pm.astimezone(UTC), _TODAY, cutoff=slot_start(pm))
    assert m3.accept["overdue"].neg > m2.accept["overdue"].neg


def test_slot_start():
    assert slot_start(datetime(2026, 11, 16, 11, 59, tzinfo=_SEOUL)).hour == 0
    assert slot_start(datetime(2026, 11, 16, 12, 0, tzinfo=_SEOUL)).hour == 12
    assert slot_start(datetime(2026, 11, 16, 23, 5, tzinfo=_SEOUL)).hour == 18


def test_slot_start_is_fixed_when_dst_repeats_midnight():
    """자정이 두 번 오는 날(America/Havana 2026-11-01) — 시간대 시작이 한 시각으로 고정된다."""
    havana = ZoneInfo("America/Havana")
    first = datetime(2026, 11, 1, 0, 30, tzinfo=havana, fold=0)
    second = datetime(2026, 11, 1, 0, 30, tzinfo=havana, fold=1)
    later = datetime(2026, 11, 1, 5, 0, tzinfo=havana)
    starts = {slot_start(t).astimezone(UTC) for t in (first, second, later)}
    assert len(starts) == 1


def test_done_at_undone_app_time_is_not_evidence():
    """되돌린 적용의 시각 기록이 지워져도, 그 시각 그대로 끝낸 것(app_time)은 증거가 아니다."""
    events = [
        _ev("todo_done", 1, tid=f"t{i}", hour=10, minutes=30, day="2026-11-15", app_time=True)
        for i in range(6)
    ]
    m = build_model(events, _NOW, _TODAY)
    assert sum(m.hours.get("*", [0.0])) == 0.0 and m.minutes == {}


def test_hidden_suggestion_is_not_ignored_until_shown_again():
    def vis(type_, hours, sid):
        return _ev(type_, 1 + hours / 24, suggestion_id=sid, kind="free_slot",
                   day="2026-11-15", ctx=_CTX)

    events = [
        vis("sugg_shown", 3, "s1"), vis("sugg_hidden", 2, "s1"),  # 숨긴 채 끝남 → 무시 아님
        vis("sugg_shown", 3, "s2"),  # 보인 채 끝남 → 무시
        # 숨겼다 다시 보였는데 반응 없음 → 무시(한 번만)
        vis("sugg_shown", 3, "s3"), vis("sugg_hidden", 2, "s3"), vis("sugg_shown", 1, "s3"),
    ]
    arm = build_model(events, _NOW, _TODAY).accept["free_slot"]
    assert arm.neg == pytest.approx(0.2 * 0.5 ** (1 / 30), rel=2e-3)  # s2, s3


def test_moves_made_by_applying_are_not_deferrals():
    events = [
        _ev("todo_moved", 2, tid="t1", source="suggestion:s1",
            **{"from": "2026-11-10", "to": "2026-11-14"}),
        _ev("todo_moved", 1, tid="t1", source="proposal:p1",
            **{"from": "2026-11-14", "to": "2026-11-15"}),
        _ev("todo_moved", 1, tid="t1", **{"from": "2026-11-15", "to": "2026-11-16"}),  # 직접
    ]
    assert build_model(events, _NOW, _TODAY).deferrals == {"t1": 1}


class _FakeBehaviorRepo:
    def __init__(self):
        self.events = []

    async def add_event(self, user_id, event, mark_stale=True):
        self.events.append(event)


class _NoSettings:
    async def find(self, user_id):
        return None


async def test_moving_timed_todo_to_another_day_is_not_retimed():
    repo = _FakeBehaviorRepo()
    svc = LearningService(repo, _NoSettings())  # type: ignore[arg-type]
    at = event_context(_SEOUL, _NOW)

    def timed(day, hour):
        start = datetime(2026, 11, day, hour, tzinfo=_SEOUL)
        return TodoSnapshot(id="t1", title="x", date_key=f"2026-11-{day}", status="not-start",
                            start_time=start, end_time=start + timedelta(hours=1))

    await svc.todo_changed("u", timed(16, 15), timed(17, 15), at)  # 날짜만 옮김(시각 그대로)
    assert [e.type for e in repo.events] == ["todo_moved"]
    await svc.todo_changed("u", timed(17, 15), timed(17, 10), at)  # 시각을 바꿈
    assert [e.type for e in repo.events] == ["todo_moved", "todo_retimed"]


# ── 빈 칸(B)·길이(C) ──────────────────────────────────────────────────────────


def _at(h, m=0):
    return datetime(2026, 11, 16, h, m, tzinfo=_SEOUL)


def test_free_slot_without_model_is_unchanged():
    todos = [TodoSnapshot(id=f"t{i}", title="x", date_key="2026-11-16", status="not-start")
             for i in range(3)]
    got = free_slot_suggestions(todos, _at(9), _at(18), 60, "Asia/Seoul", _T)
    expected = find_free_slots(_at(9).astimezone(UTC), _at(18).astimezone(UTC), [],
                               timedelta(minutes=60), 3)
    assert [c.slot for c in got] == expected
    assert all(c.reason_code == "free_slot" and not c.learned for c in got)


def test_free_slot_prefers_usual_hour_and_learned_length():
    hours = [0.0] * 24
    hours[14] = 10.0
    model = BehaviorModel(
        hours={"*": hours, "공부": hours}, minutes={"*": [45] * 4, "공부": [45] * 4}
    )
    todo = TodoSnapshot(id="t1", title="x", date_key="2026-11-16", status="not-start",
                        tags=("공부",))
    [got] = free_slot_suggestions([todo], _at(9), _at(18), 60, "Asia/Seoul", _T, model=model)
    assert got.slot[0].astimezone(_SEOUL) == _at(14)
    # 전체 (4×45 + 3×60) / 7 ≈ 51.4, 태그 (4×45 + 3×51.4) / 7 ≈ 47.8 → 45
    assert got.reason_code == "free_slot_usual_time" and got.learned
    assert got.reason == "평소 14시쯤 하던 일이에요 · 보통 45분 걸렸어요"


def test_free_slot_placed_by_learned_profile_is_learned_even_if_not_usual():
    """학습한 시간대로 칸을 골랐으면(증거 충분) 평소 시간이 아니어도 learned=true."""
    hours = [0.0] * 24
    hours[20] = 10.0  # 일하는 시간 밖 — 고른 칸은 '평소 하던 시간' 이 아니다
    model = BehaviorModel(hours={"*": hours})
    todo = TodoSnapshot(id="t1", title="x", date_key="2026-11-16", status="not-start")
    [got] = free_slot_suggestions([todo], _at(9), _at(18), 60, "Asia/Seoul", _T, model=model)
    assert got.reason_code == "free_slot" and got.learned


def test_estimate_minutes_shrinks_toward_default():
    assert estimate_minutes(BehaviorModel(), "x", 50) == (50, False)
    # 전체 기록이 3건 미만이면 기본값 그대로(1~2건으로 칸 길이를 바꾸지 않는다)
    assert estimate_minutes(BehaviorModel(minutes={"*": [120]}), None, 60) == (60, False)
    assert estimate_minutes(BehaviorModel(minutes={"*": [15]}), None, 60) == (60, False)


def test_estimate_minutes_keeps_unusual_default():
    # 기본 20분이고 늘 20분 — 15분 단위로 맞춰도 같으니 기본값 그대로("보통 15분" 아님)
    assert estimate_minutes(BehaviorModel(minutes={"*": [20] * 5}), None, 20) == (20, False)
    # 긴 기본값은 240분으로 자르지 않는다
    assert estimate_minutes(BehaviorModel(minutes={"*": [480] * 5}), None, 480) == (480, False)
    assert estimate_minutes(BehaviorModel(minutes={"*": [420] * 9}), None, 480) == (435, True)


def test_estimate_minutes_learned_with_few_tag_samples():
    """태그 기록이 1건이어도 전체 기록이 충분하고 길이가 기본값과 다르면 학습값이다."""
    m = BehaviorModel(minutes={"*": [30, 30, 30, 90], "work": [90]})
    minutes, learned = estimate_minutes(m, "work", 30)
    assert minutes != 30 and learned
    # 추정이 기본값과 같으면 "보통 N분" 이라 할 것이 없다
    assert estimate_minutes(BehaviorModel(minutes={"*": [30] * 5}), None, 30) == (30, False)


def test_hour_profile_one_tag_event_keeps_global_evidence():
    glob = [0.0] * 24
    glob[9] = 40.0
    work = [0.0] * 24
    work[15] = 1.0
    profile = hour_profile(BehaviorModel(hours={"*": glob, "work": work}), "work")
    assert profile is not None  # 태그 1건 때문에 학습한 시간대를 끄지 않는다
    probs, _ = profile
    assert max(range(24), key=lambda h: probs[h]) == 9  # 전체 쪽으로 당겨져 있다


# ── 미룸(D) ───────────────────────────────────────────────────────────────────


def test_deferred_overdue_is_left_out_and_never_offers_drop():
    once = TodoSnapshot(id="t1", title="x", date_key="2026-11-10", status="not-start")
    twice = TodoSnapshot(id="t2", title="y", date_key="2026-11-10", status="not-start")
    missed = missed_todos([once, twice], _TODAY, {"t1": 1, "t2": 2}, [])
    [got] = overdue_suggestions(missed, _TODAY, _T)
    assert got.todo_id == "t1" and got.reason_code == "overdue"
    assert [a.code for a in got.actions] == ["to_today", "to_tomorrow"]
    assert got.urgency == pytest.approx(1 + 6 / 7)


def test_context_of():
    assert context_of(datetime(2026, 11, 21, 19, tzinfo=_SEOUL)) == {
        "wk": "weekend",
        "dp": "evening",
    }


# ── 효과 지표 ─────────────────────────────────────────────────────────────────


def test_metrics_count_each_suggestion_once_net_of_undo():
    def r(type_, minutes, sid, **kw):
        return _ev(type_, minutes / 1440, suggestion_id=sid, kind="overdue",
                   day="2026-11-16", ctx=_CTX, **kw)

    events = [
        r("sugg_shown", 10, "s1"), r("sugg_applied", 9, "s1", todo_id="t1"),
        r("sugg_undone", 8, "s1"), r("sugg_applied", 7, "s1", todo_id="t1"),  # 다시 적용
        r("sugg_shown", 10, "s2"), r("sugg_applied", 9, "s2", todo_id="t2"),
        r("sugg_undone", 8, "s2"),  # 되돌리고 끝
        r("sugg_shown", 10, "s3"), r("sugg_dismissed", 9, "s3"),
    ]
    m = learning_metrics(events, True, False)
    assert (m.shown, m.applied, m.undone, m.dismissed) == (3, 1, 1, 1)
    assert m.applied <= m.shown


# ── DB 흐름 ───────────────────────────────────────────────────────────────────

_USER = "usr_ai_learning"


@pytest.fixture
async def factory():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            if await s.scalar(text("SELECT to_regclass('public.ai_behavior_events')")) is None:
                pytest.skip("TEST_DATABASE_URL 의 DB 가 최신 마이그레이션이 아니다")
    except OSError:
        pytest.skip("test DB unavailable")
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
        await s.execute(
            text(
                "INSERT INTO users (id, email, created_at, country, timezone)"
                " VALUES (:id, 'learn@example.invalid', now(), 'KR', 'Asia/Seoul')"
            ),
            {"id": _USER},
        )
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, created_at, tags)"
                " VALUES"
                " ('todo_lr_late', :u, '미룬 보고서', 'not-start', '2026-11-10', now(), '{}'),"
                " ('todo_lr_free', :u, '시간 없는 일', 'not-start', '2026-11-16', now(), '{공부}')"
            ),
            {"u": _USER},
        )
    yield f
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
    await engine.dispose()


async def _cache_model(repo: BehaviorRepository, model: BehaviorModel) -> None:
    """지금 기록·_NOW 시간대의 캐시로 저장 — 다음 추천이 이 통계를 그대로 쓴다."""
    sig = await repo.event_signature(_USER)
    assert await repo.save_model(_USER, model, _NOW, cache_key(sig, slot_start(_LOCAL_NOW)), sig)


async def _events(s) -> list[tuple[str, str | None]]:
    rows = await s.execute(
        text(
            "SELECT type, todo_id FROM ai_behavior_events WHERE user_id = :u"
            " ORDER BY created_at, id"
        ),
        {"u": _USER},
    )
    return [(r[0], r[1]) for r in rows]


async def test_records_reactions_and_todo_changes(factory):
    async with factory.begin() as s:
        got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
        by_kind = {g.kind: g for g in got}
        assert by_kind["overdue"].payload["reason_code"] == "overdue"
        assert [a["code"] for a in by_kind["overdue"].payload["actions"]] == [
            "to_today",
            "to_tomorrow",
        ]
        await ApplySuggestionUseCase(_svc(s)).execute(_USER, by_kind["overdue"].id, 1, now=_NOW)
        await DismissSuggestionUseCase(_svc(s)).execute(
            _USER, by_kind["free_slot"].id, "wrong_time"
        )
        await DismissSuggestionUseCase(_svc(s)).execute(_USER, by_kind["free_slot"].id)  # 한 번만
        events = await _events(s)
    assert sorted(events) == sorted(
        [
            ("sugg_shown", "todo_lr_late"),
            ("sugg_shown", "todo_lr_free"),
            ("todo_moved", "todo_lr_late"),  # 적용도 할 일 수정이라 남는다(출처 붙음 — 미룸 아님)
            ("sugg_applied", "todo_lr_late"),
            ("sugg_dismissed", "todo_lr_free"),
        ]
    )
    async with factory.begin() as s:
        repo = BehaviorRepository(s)
        cached = await repo.find_model(_USER)
        # 추천 때 계산 → 그 뒤 적용·넘김 기록으로 서명이 달라졌다(다시 계산해야 함)
        assert cached is not None and not cached[2].startswith(
            await repo.event_signature(_USER) + "@"
        )
        # 반응은 다음 시간대부터 순위에 쓴다 — 넘김은 실제 시각에 남으니 그 뒤 시간대로 본다
        later = (datetime.now(UTC) + timedelta(days=1)).astimezone(_SEOUL)
        model = await LearningService(repo, AiSettingsRepository(s)).model(_USER, later)
        assert model.deferrals == {}  # 추천대로 옮긴 것은 미룸이 아니다
        assert model.reactions == 2
        cached = await repo.find_model(_USER)
        assert cached is not None and cached[2].startswith(
            await repo.event_signature(_USER) + "@"
        )


async def _legacy_drop_row(s) -> Suggestion:
    """예전 규칙이 저장한 '내려놓기' 행 — 지금은 만들지 않지만 적용·되돌리기는 돼야 한다."""
    return await SuggestionRepository(s).insert_if_absent(
        Suggestion(
            id="sugg_lr_drop",
            user_id=_USER,
            date_key=_TODAY.isoformat(),
            kind="overdue",
            todo_id="todo_lr_late",
            created_at=_NOW,
            payload={
                "title": "미룬 보고서",
                "reason_code": "overdue_deferred",
                "actions": [
                    {"label": "내려놓기", "patch": {}, "code": "drop"},
                    {"label": "오늘로", "patch": {"date_key": "2026-11-16"}, "code": "to_today"},
                ],
            },
        )
    )


async def test_drop_goes_to_trash_and_undo_restores(factory):
    async with factory.begin() as s:
        overdue = await _legacy_drop_row(s)
        # 오래된 화면: 0번이 '오늘로' 였다고 믿고 code 를 같이 보내면 거부된다
        with pytest.raises(AiSuggestionActionInvalidException):
            await ApplySuggestionUseCase(_svc(s)).execute(
                _USER, overdue.id, 0, now=_NOW, action_code="to_today"
            )
        applied = await ApplySuggestionUseCase(_svc(s)).execute(
            _USER, overdue.id, now=_NOW, action_code="drop"
        )
        assert applied.applied["dropped"] is True
        assert await TodoRepository(s).find_by_id("todo_lr_late", _USER) is None  # 휴지통
        await UndoSuggestionUseCase(_svc(s)).execute(_USER, overdue.id)
        assert (await TodoRepository(s).find_by_id("todo_lr_late", _USER)) is not None


async def test_undo_drop_after_manual_restore(factory):
    """내려놓은 할 일을 휴지통에서 직접 되살렸어도 추천은 되돌릴 수 있다."""
    async with factory.begin() as s:
        svc = _svc(s)
        overdue = await _legacy_drop_row(s)
        await ApplySuggestionUseCase(svc).execute(_USER, overdue.id, now=_NOW, action_code="drop")
        assert await svc.todos.restore(_USER, "todo_lr_late")  # 사용자가 휴지통에서 직접
        undone = await UndoSuggestionUseCase(svc).execute(_USER, overdue.id)
        assert undone.status == "shown"


async def test_rule_dropout_is_not_hidden_but_rank_hide_is(factory):
    """규칙에서 빠진 추천은 숨김이 아니고(보였던 동안 반응 없으면 무시), 순위에서 숨긴 것만 숨김."""
    async with factory.begin() as s:
        got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
        assert {g.kind for g in got} >= {"overdue", "free_slot"}
        # 지난 마감이 더는 후보가 아니게(14일 밖) — 학습 알림 없이 직접 고친다
        await s.execute(text("UPDATE todos SET date_key = '2026-10-01' WHERE id = 'todo_lr_late'"))
        # 빈 칸 종류를 거의 늘 숨기는 통계(반응 충분) — 캐시를 지금 서명으로 저장
        low = BehaviorModel(accept={"free_slot": Arm(0, 5000)}, reactions=100)
        await _cache_model(BehaviorRepository(s), low)
    for _ in range(2):  # 두 번 불러도 한 번만 남긴다
        async with factory.begin() as s:
            got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
            assert got == []
    async with factory.begin() as s:
        events = await _events(s)
        assert events.count(("sugg_hidden", "todo_lr_free")) == 1
        assert ("sugg_hidden", "todo_lr_late") not in events
        # 다시 잘 받아들이는 통계 → 다시 보이고 sugg_shown 이 또 남는다
        high = BehaviorModel(accept={"free_slot": Arm(5000, 0)}, reactions=100)
        await _cache_model(BehaviorRepository(s), high)
    async with factory.begin() as s:
        got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
        [free] = got
        assert free.kind == "free_slot" and "hidden" not in free.payload
    async with factory.begin() as s:  # text() 조회는 autoflush 하지 않아 커밋 뒤에 본다
        events = await _events(s)
    assert events.count(("sugg_shown", "todo_lr_free")) == 2


async def test_overdue_is_never_hidden_by_rank(factory):
    async with factory.begin() as s:
        low = BehaviorModel(accept={"overdue": Arm(0, 5000)}, reactions=100)
        await _cache_model(BehaviorRepository(s), low)
    async with factory.begin() as s:
        got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
    assert "overdue" in {g.kind for g in got}


async def test_payload_update_does_not_overwrite_concurrent_apply(factory):
    async with factory.begin() as s:
        got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
        overdue = next(g for g in got if g.kind == "overdue")
    async with factory() as a:  # GET 이 행을 읽은 뒤
        await a.begin()
        [prev] = [x for x in await SuggestionRepository(a).list_for_date(_USER, "2026-11-16")
                  if x.id == overdue.id]
        async with factory.begin() as b:  # 다른 요청이 적용하고 커밋
            await ApplySuggestionUseCase(_svc(b)).execute(
                _USER, overdue.id, now=_NOW, action_code="to_today"
            )
        updated = await SuggestionRepository(a).update_payload_if_shown(
            prev.id, _USER, {**prev.payload, "hidden": True}
        )
        await a.commit()
    assert updated is None
    async with factory.begin() as s:
        row = await SuggestionRepository(s).find_by_id(overdue.id, _USER)
        assert row.status == "applied" and row.applied is not None


async def test_new_event_after_recompute_is_not_lost(factory):
    async with factory.begin() as s:
        learning = LearningService(BehaviorRepository(s), AiSettingsRepository(s))
        await learning.model(_USER, _LOCAL_NOW)
    async with factory.begin() as s:  # 계산 뒤 들어온 기록
        await BehaviorRepository(s).add_event(
            _USER,
            BehaviorEvent(type="todo_moved", created_at=_NOW, todo_id="todo_lr_late",
                          data={"from": "2026-11-10", "to": "2026-11-12"}),
        )
    async with factory.begin() as s:
        learning = LearningService(BehaviorRepository(s), AiSettingsRepository(s))
        model = await learning.model(_USER, _LOCAL_NOW)  # 6시간 안이어도 다시 계산
        assert model.deferrals == {"todo_lr_late": 1}


async def test_dismiss_closes_dropped_suggestion(factory):
    """내려놓은 할 일이 영구 삭제돼 되돌릴 수 없으면 넘기기로 닫는다(넘김으로 기록하지 않음)."""
    async with factory.begin() as s:
        svc = _svc(s)
        overdue = await _legacy_drop_row(s)
        await ApplySuggestionUseCase(svc).execute(_USER, overdue.id, now=_NOW, action_code="drop")
        await s.execute(text("DELETE FROM todos WHERE id = 'todo_lr_late'"))  # 영구 삭제
        with pytest.raises(AiSuggestionNotFoundException):
            await UndoSuggestionUseCase(svc).execute(_USER, overdue.id)
    async with factory.begin() as s:
        closed = await DismissSuggestionUseCase(_svc(s)).execute(_USER, overdue.id)
        assert closed.status == "dismissed"
        assert ("sugg_dismissed", "todo_lr_late") not in await _events(s)


async def test_learning_off_records_nothing_and_reset_clears(factory):
    async with factory.begin() as s:
        await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
        assert await _events(s)
        await AiSettingsUseCase(AiSettingsRepository(s)).patch(_USER, {"learning_enabled": False})
    async with factory.begin() as s:
        svc = _svc(s)
        assert await svc.learning.model(_USER, _LOCAL_NOW) is None
        await svc.learning.reset(_USER)
        got = await GetSuggestionsUseCase(svc).execute(_USER, _TODAY + timedelta(days=1),
                                                       now=_NOW + timedelta(days=1))
        assert got  # 추천은 그대로 나온다
        assert await _events(s) == []
        assert all(not g.payload["learned"] for g in got)


async def test_usage_learning_metrics(factory):
    from app.ai.application.use_cases.usage import AiUsageService, GetAiUsageUseCase
    from app.ai.infrastructure.persistence.repositories.suggestion_repo import AiUsageRepository
    from app.ai.presentation.responses.responses import LearningMetricsResponse
    from app.user.infrastructure.persistence.repositories.user_repo import UserRepository

    async with factory.begin() as s:
        got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=_NOW)
        overdue = next(g for g in got if g.kind == "overdue")
        await ApplySuggestionUseCase(_svc(s)).execute(_USER, overdue.id, 0, now=_NOW)
        await UndoSuggestionUseCase(_svc(s)).execute(_USER, overdue.id)
        # 되돌리면 적용이 남긴 '옮김' 도 지운다 — 되돌린 변경은 세지 않는다
        assert [t for t, _ in await _events(s)].count("todo_moved") == 0
    async with factory.begin() as s:
        learning = LearningService(BehaviorRepository(s), AiSettingsRepository(s))
        usage = AiUsageService(AiUsageRepository(s), UserRepository(s), 50, 1000)
        report = await GetAiUsageUseCase(usage, learning).execute(
            _USER, now=_NOW
        )
    m = report.learning
    assert m is not None and m.enabled and not m.ready
    # 적용 → 되돌림은 '되돌림' 하나(적용으로 세지 않는다)
    assert (m.shown, m.applied, m.undone, m.dismissed) == (2, 0, 1, 0)
    resp = LearningMetricsResponse.from_metrics(m)
    assert (resp.accept_rate, resp.undo_rate) == (0.0, 1.0)  # 되돌림 / (적용 + 되돌림)


async def test_acting_on_one_suggestion_keeps_others_in_same_slot(factory, monkeypatch):
    """반응 24건(지난 마감 넘김 4) — 지난 마감 하나를 넘겨도 같은 시간대 안에서 남은 지난 마감
    추천은 그대로 보인다(통계가 다시 계산돼도 이번 시간대 반응은 다음 시간대부터)."""
    import app.ai.application.use_cases.suggestions as sugg_mod

    clock = {"now": _NOW}
    real = sugg_mod.event_context
    monkeypatch.setattr(
        sugg_mod, "event_context", lambda tz, now=None: real(tz, now or clock["now"])
    )
    async with factory.begin() as s:
        values = ", ".join(
            f"('todo_lr_o{i:02d}', :u, '밀린 일 {i}', 'not-start', '2026-11-{1 + i % 9:02d}',"
            " now(), '{}')"
            for i in range(19)
        )
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, created_at, tags)"
                f" VALUES {values}"
            ),
            {"u": _USER},
        )
        repo = BehaviorRepository(s)
        for e in _reacted_24():
            await repo.add_event(_USER, e)

    async def visible(at: datetime):
        async with factory.begin() as s:
            got = await GetSuggestionsUseCase(_svc(s)).execute(_USER, _TODAY, now=at)
        return {g.todo_id: g for g in got if g.kind == "overdue"}

    first = await visible(_NOW)
    assert 0 < len(first) < 20  # 일부만 보인다(순위 학습 중)
    target = sorted(first)[0]
    clock["now"] = _NOW + timedelta(minutes=5)
    async with factory.begin() as s:
        await DismissSuggestionUseCase(_svc(s)).execute(_USER, first[target].id, "not_needed")
    second = await visible(_NOW + timedelta(minutes=10))
    assert set(second) == set(first) - {target}
    # 다음 시간대에는 넘김을 배운다
    async with factory.begin() as s:
        learning = LearningService(BehaviorRepository(s), AiSettingsRepository(s))
        am = await learning.model(_USER, _LOCAL_NOW + timedelta(minutes=10))
        pm = await learning.model(_USER, _LOCAL_NOW + timedelta(hours=3))
    assert pm.accept["overdue"].neg > am.accept["overdue"].neg


async def test_reopen_forgets_same_day_done(factory):
    """실수로 끝냄을 눌렀다 풀면 그날 끝냄 기록을 지운다 — 여러 번 눌렀다 풀어도 한 번."""
    open_ = TodoSnapshot(id="todo_lr_free", title="x", date_key="2026-11-16",
                         status="not-start", tags=("공부",))
    done = replace(open_, status="done")
    async with factory.begin() as s:
        repo = BehaviorRepository(s)
        await repo.add_event(_USER, BehaviorEvent(  # 어제 끝낸 기록 — 남는다
            "todo_done", _NOW - timedelta(days=1), "todo_lr_free",
            {"hour": 9, "day": "2026-11-15"}))
        await repo.add_event(_USER, BehaviorEvent(  # 추천 적용이 남긴 기록 — 되돌리기가 맡는다
            "todo_done", _NOW, "todo_lr_free",
            {"hour": 9, "day": "2026-11-16", "source": "suggestion:s1"}))
        learning = LearningService(repo, AiSettingsRepository(s))
        at = event_context(_SEOUL, _NOW)
        for _ in range(3):
            await learning.todo_changed(_USER, open_, done, at)
            await learning.todo_changed(_USER, done, open_, at)
        await learning.todo_changed(_USER, open_, done, at)
    async with factory.begin() as s:
        rows = await s.execute(
            text(
                "SELECT data->>'day', data->>'source' FROM ai_behavior_events"
                " WHERE user_id = :u AND type = 'todo_done' ORDER BY created_at, id"
            ),
            {"u": _USER},
        )
        assert sorted((r[0], r[1] or "") for r in rows) == [
            ("2026-11-15", ""),
            ("2026-11-16", ""),
            ("2026-11-16", "suggestion:s1"),
        ]


async def test_undo_marks_done_at_app_time_before_forgetting_source(factory):
    """적용 → 사용자가 끝냄 → 되돌림: 적용의 시간 기록을 지워도 끝냄은 앱이 정한 시각으로 남는다.

    표시가 없으면 남은 끝냄이 '사용자가 정한 시각' 으로 세어져 앱이 고른 칸이 '평소 시간' 이 됐다.
    사용자가 그 뒤 직접 옮긴 다음의 끝냄은 표시하지 않는다."""
    async with factory.begin() as s:
        repo = BehaviorRepository(s)

        async def add(type_, minutes_ago, tid, **data):
            await repo.add_event(_USER, BehaviorEvent(
                type_, _NOW - timedelta(minutes=minutes_ago), tid, data))

        await add("todo_retimed", 60, "todo_a", hour=10, minutes=30, source="suggestion:s1")
        await add("todo_done", 50, "todo_a", hour=10, minutes=30, day="2026-11-16")
        await add("todo_retimed", 40, "todo_b", hour=10, minutes=30, source="suggestion:s1")
        await add("todo_retimed", 30, "todo_b", hour=15, minutes=60)  # 사용자가 직접 옮김
        await add("todo_done", 20, "todo_b", hour=15, minutes=60, day="2026-11-16")
        await add("todo_done", 10, "todo_c", hour=9, minutes=30, day="2026-11-16")  # 무관
        await LearningService(repo, AiSettingsRepository(s)).forget_source(
            _USER, "suggestion:s1"
        )
    async with factory.begin() as s:
        rows = await s.execute(
            text(
                "SELECT todo_id, type, data->>'app_time', data->>'source' FROM ai_behavior_events"
                " WHERE user_id = :u ORDER BY created_at, id"
            ),
            {"u": _USER},
        )
        assert [tuple(r) for r in rows] == [
            ("todo_a", "todo_done", "true", None),
            ("todo_b", "todo_retimed", None, None),
            ("todo_b", "todo_done", None, None),
            ("todo_c", "todo_done", None, None),
        ]


async def test_reset_during_recompute_does_not_resave_stale_model(factory):
    """통계를 다시 계산하는 사이 `DELETE /ai/learning` 이 커밋되면 옛 통계를 저장하지 않는다."""
    async with factory.begin() as s:
        await BehaviorRepository(s).add_event(_USER, BehaviorEvent(
            "todo_moved", _NOW, "todo_lr_late", {"from": "2026-11-10", "to": "2026-11-12"}))

    async def model_rows() -> int:
        async with factory.begin() as s:
            return int(await s.scalar(
                text("SELECT count(*) FROM ai_user_models WHERE user_id = :u"), {"u": _USER}
            ))

    # 1) 계산 중(서명·기록을 읽음) → 지우기 커밋 → 저장: 건너뛴다
    async with factory() as a:
        await a.begin()
        repo_a = BehaviorRepository(a)
        sig = await repo_a.event_signature(_USER)
        async with factory.begin() as b:
            await BehaviorRepository(b).reset(_USER)
        saved = await repo_a.save_model(_USER, BehaviorModel(reactions=5), _NOW, f"{sig}@0", sig)
        await a.commit()
    assert saved is False and await model_rows() == 0

    # 2) 저장이 먼저(커밋 전) → 지우기는 저장이 커밋될 때까지 기다렸다 지운다
    async with factory.begin() as s:
        await BehaviorRepository(s).add_event(_USER, BehaviorEvent(
            "todo_moved", _NOW, "todo_lr_late", {"from": "2026-11-10", "to": "2026-11-12"}))

    async def reset() -> None:
        async with factory.begin() as b:
            await BehaviorRepository(b).reset(_USER)

    async with factory() as a:
        await a.begin()
        repo_a = BehaviorRepository(a)
        sig = await repo_a.event_signature(_USER)
        assert await repo_a.save_model(_USER, BehaviorModel(), _NOW, f"{sig}@0", sig)
        task = asyncio.create_task(reset())
        await asyncio.sleep(0.3)
        assert not task.done()  # 저장한 요청이 끝나길 기다린다
        await a.commit()
    await asyncio.wait_for(task, 5)
    assert await model_rows() == 0
