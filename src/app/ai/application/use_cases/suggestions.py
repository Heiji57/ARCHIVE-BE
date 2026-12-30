"""AI 추천(5a, 규칙 기반) — 계산·저장·적용·넘기기·되돌리기.

추천은 요청 때 계산해 저장하고, 같은 날 다시 부르면 상태를 이어 쓴다(넘긴 것은 다시 안 나옴).
적용은 할 일 수정 규칙을 그대로 타고, 바꾼 필드의 이전 값을 남겨 되돌릴 수 있게 한다.
추천은 LLM 을 부르지 않아 사용량에 세지 않는다.

행동 학습을 켜 두면(기본) 보임·적용·넘김·되돌림을 기록하고, 쌓인 통계로 순서·노출(받아들일
확률)·빈 칸 시각과 길이·버튼 순서를 정한다(`LearningService`, `suggestion_ranker`).
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.ai.application.ports import CommitPort, TodoPort
from app.ai.application.services.learning import LearningService, event_context
from app.ai.domain.exceptions.exceptions import (
    AiSuggestionActionInvalidException,
    AiSuggestionNotFoundException,
    AiSuggestionStaleException,
)
from app.ai.domain.models.learning import BehaviorModel
from app.ai.domain.models.snapshots import TodoSnapshot
from app.ai.domain.models.suggestion import Suggestion, SuggestionAction, SuggestionCandidate
from app.ai.domain.repositories.repository import ISuggestionRepository
from app.ai.domain.services.suggestion_ranker import context_of, rank, rank_seed
from app.ai.domain.services.suggestion_rules import (
    HABIT_HISTORY_DAYS,
    HISTORY_DAYS,
    MESSENGER_MAX_OVERDUE,
    MISSED_WINDOW_DAYS,
    MOVE_CODES,
    commit_match_suggestions,
    free_slot_suggestions,
    habit_suggestions,
    missed_todos,
    normalize_title,
    overdue_suggestions,
    schedule_overdue,
    texts,
)
from app.settings.domain.models.preferences import parse_hhmm
from app.settings.domain.models.user_settings import UserSettings
from app.settings.domain.repositories.repository import IUserSettingsRepository
from app.shared.domain.utils.id import generate_id
from app.user.domain.repositories.repository import IUserRepository

_KIND_ORDER = {"overdue": 0, "free_slot": 1, "habit": 2, "commit_match": 3, "unscheduled_long": 4}
_SLOT_ACTIONS = ("schedule", "add")  # 캘린더 칸을 쓰는 행동 — 적용 때 칸이 비었는지 본다
_OVERDUE_FETCH = 500  # 기간 안의 지난 일을 모두 읽고 거른다


class SuggestionService:
    """추천 유스케이스들이 공유하는 의존성 묶음."""

    def __init__(
        self,
        repo: ISuggestionRepository,
        todos: TodoPort,
        commits: CommitPort,
        settings_repo: IUserSettingsRepository,
        user_repo: IUserRepository,
        learning: LearningService,
    ) -> None:
        self.repo = repo
        self.todos = todos
        self.commits = commits
        self.settings_repo = settings_repo
        self.user_repo = user_repo
        self.learning = learning

    async def context(self, user_id: str) -> tuple[UserSettings, ZoneInfo]:
        settings = await self.settings_repo.find_by_user_id(user_id) or UserSettings.default(
            user_id
        )
        user = await self.user_repo.find_by_id(user_id)
        return settings, ZoneInfo(user.timezone if user else "UTC")

    async def record(
        self,
        suggestion: Suggestion,
        type_: Literal[
            "sugg_shown", "sugg_hidden", "sugg_applied", "sugg_dismissed", "sugg_undone"
        ],
        tz: ZoneInfo,
        now: datetime | None = None,
        **extra: Any,
    ) -> None:
        at = event_context(tz, now)
        await self.learning.record(
            suggestion.user_id,
            type_,
            at,
            {
                "suggestion_id": suggestion.id,
                "kind": suggestion.kind,
                "day": at.day,
                "ctx": at.ctx,
                "tag": suggestion.payload.get("tag"),
                **extra,
            },
            todo_id=suggestion.todo_id,
        )


class GetSuggestionsUseCase:
    def __init__(self, svc: SuggestionService) -> None:
        self._svc = svc

    async def execute(
        self,
        user_id: str,
        day: date,
        now: datetime | None = None,
        show: Callable[[list[SuggestionCandidate]], SuggestionCandidate | None] | None = None,
        until: datetime | None = None,
    ) -> list[Suggestion]:
        """놓친 할 일 거르기·칸 붙이기·습관은 앱만. 지난 지 7일까지만 보는 것은 메신저(`show`)도 같다.

        `show` 를 주면(메신저) 후보 중 그것이 고른 하나만 저장·기록한다 — 사용자에게 안 보인
        후보가 '무시' 로 학습되지 않게. 이때는 커밋을 조회하지 않고(commit_match 를 쓰지 않음, 버튼
        응답 시간 안에 끝나게) 숨김 표시도 남기지 않는다. 없으면(앱) 지금까지와 같다.
        `until`(메신저)은 빈 칸을 그 시각 안에 맞춘다(길면 줄인다)."""
        settings, tz = await self._svc.context(user_id)
        now = (now or datetime.now(UTC)).astimezone(tz)
        model = await self._svc.learning.model(user_id, now)
        existing = {
            (s.kind, s.todo_id): s
            for s in await self._svc.repo.list_for_date(user_id, day.isoformat())
        }
        candidates = await self._candidates(
            user_id, day, now, settings, tz, model, list(existing.values()),
            for_app=show is None, until=until,
        )
        ranked = model is not None and model.can_rank
        hidden_by_rank: set[tuple[str, str]] = set()
        if model is not None:
            ctx = context_of(now)
            before: set[tuple[str, str]] = {(c.kind, c.todo_id) for c in candidates}
            candidates = rank(
                candidates,
                model,
                ctx,
                rank_seed(user_id, day.isoformat(), ctx),
                never_hide=("overdue",) if show is None else (),
            )
            kept: set[tuple[str, str]] = {(c.kind, c.todo_id) for c in candidates}
            hidden_by_rank = before - kept
        order = {(c.kind, c.todo_id): i for i, c in enumerate(candidates)}

        if show is not None:
            open_ = [
                c
                for c in candidates
                if (prev := existing.get((c.kind, c.todo_id))) is None or prev.status == "shown"
            ]
            picked = show(open_)
            candidates = [picked] if picked is not None else []
            hidden_by_rank = set()

        shown: list[Suggestion] = []
        for c in candidates:
            prev = existing.get((c.kind, c.todo_id))
            if prev is not None and prev.status != "shown":
                continue  # 넘겼거나 이미 적용한 추천은 다시 내지 않는다
            payload = _payload(c)
            if prev is not None and show is not None:
                # 메신저는 있는 행의 값(앱 카드가 보여 준 시각)을 덮지 않는다 — 숨김 표시만 지운다.
                payload = {k: v for k, v in prev.payload.items() if k != "hidden"}
            if prev is None:
                # 같은 날을 동시에 두 번 불러도 한 행 — 늦은 쪽은 먼저 들어간 행을 받는다.
                new_id = generate_id("sugg")
                saved = await self._svc.repo.insert_if_absent(
                    Suggestion(
                        id=new_id,
                        user_id=user_id,
                        date_key=day.isoformat(),
                        kind=c.kind,
                        todo_id=c.todo_id,
                        payload=payload,
                        created_at=datetime.now(UTC),
                    )
                )
                if saved.status != "shown":
                    continue
                if saved.id == new_id:
                    await self._svc.record(saved, "sugg_shown", tz, now)
            elif prev.payload != payload:
                updated = await self._svc.repo.update_payload_if_shown(prev.id, user_id, payload)
                if updated is None:
                    continue  # 그사이 다른 요청이 적용·넘김 — 그 상태를 덮어쓰지 않는다
                saved = updated
                if prev.payload.get("hidden"):
                    # 숨겼던 추천이 다시 보인다 — 이제부터 반응이 없으면 다시 '무시'로 센다.
                    await self._svc.record(saved, "sugg_shown", tz, now)
            else:
                saved = prev
            shown.append(saved)
        await self._mark_hidden(
            [s for k, s in existing.items() if k in hidden_by_rank], tz, now
        )
        if ranked:
            shown.sort(key=lambda s: order.get((s.kind, s.todo_id), 99))
        else:
            shown.sort(key=lambda s: _KIND_ORDER.get(s.kind, 9))
        return shown

    async def _mark_hidden(
        self, rows: Iterable[Suggestion], tz: ZoneInfo, now: datetime
    ) -> None:
        """이미 보였는데 이번엔 **순위에서 숨긴** 추천에 표시를 남긴다.

        사용자가 볼 수 없던 추천을 '무시'로 벌점 주지 않게 `sugg_hidden` 을 한 번 남기고
        `payload.hidden` 으로 표시해 다음 요청에서 또 남기지 않는다. 다시 보이면 payload 가 새로
        쓰여 표시가 지워지고 `sugg_shown` 을 다시 남긴다(그 뒤 반응이 없으면 다시 '무시').
        규칙에서 빠진 추천(지난 날짜, 남은 빈 칸 없음 등)은 표시하지 않는다 — 보였던 동안
        반응이 없었으면 그대로 '무시'다.
        """
        for prev in rows:
            if prev.status != "shown" or prev.payload.get("hidden"):
                continue
            saved = await self._svc.repo.update_payload_if_shown(
                prev.id, prev.user_id, {**prev.payload, "hidden": True}
            )
            if saved is not None:
                await self._svc.record(saved, "sugg_hidden", tz, now)

    async def _candidates(
        self,
        user_id: str,
        day: date,
        now: datetime,
        settings: UserSettings,
        tz: ZoneInfo,
        model: BehaviorModel | None,
        today_rows: list[Suggestion],
        for_app: bool,
        until: datetime | None = None,
    ) -> list[SuggestionCandidate]:
        """`for_app` 이 아니면(메신저) 커밋을 조회하지 않고 놓친 일 거르기·칸·습관도 없다."""
        t = texts(settings.locale)
        today = day == now.date()
        todos = await self._svc.todos.list_on(user_id, day.isoformat())
        busy = [(x.start_time, x.end_time) for x in todos if x.is_timed]
        history: list[Suggestion] = []
        missed: list[TodoSnapshot] = []
        overdue: list[SuggestionCandidate] = []
        since = (day - timedelta(days=MISSED_WINDOW_DAYS)).isoformat()
        if today and for_app:
            history = await self._svc.repo.list_resolved_since(
                user_id, (day - timedelta(days=HISTORY_DAYS - 1)).isoformat()
            )
            late = await self._svc.todos.list_overdue(
                user_id,
                str(tz),
                limit=_OVERDUE_FETCH,
                today=day.isoformat(),
                since=since,
            )
            missed = missed_todos(late, day, model.deferrals if model else {}, history)
            # 오늘 이미 넘긴 일이 칸·개수를 차지하지 않게.
            closed = {
                r.todo_id for r in today_rows if r.kind == "overdue" and r.status != "shown"
            }
            overdue = overdue_suggestions([x for x in missed if x.id not in closed], day, t)
        elif today:
            late = await self._svc.todos.list_overdue(
                user_id, str(tz), limit=20, today=day.isoformat(), since=since
            )
            overdue = overdue_suggestions(late, day, t, limit=MESSENGER_MAX_OVERDUE)

        free: list[SuggestionCandidate] = []
        hours = settings.work_schedule.hours_on(day)
        if hours is not None and day >= now.date():
            work_start = datetime.combine(day, parse_hhmm(hours.start), tz)
            work_end = datetime.combine(day, parse_hhmm(hours.end), tz)
            free = free_slot_suggestions(
                todos,
                work_start,
                work_end,
                settings.default_todo_minutes,
                str(tz),
                t,
                now=now if today else None,
                model=model,
                until=until,
            )
            if today and for_app and model is not None:
                overdue = schedule_overdue(
                    overdue,
                    {x.id: x for x in missed},
                    [*busy, *(c.slot for c in free if c.slot)],  # type: ignore[list-item]
                    work_start,
                    work_end,
                    settings.default_todo_minutes,
                    str(tz),
                    t,
                    now,
                    model,
                )

        habits: list[SuggestionCandidate] = []
        if today and for_app and model is not None:
            past = await self._svc.todos.list_range(
                user_id,
                (day - timedelta(days=HABIT_HISTORY_DAYS)).isoformat(),
                (day - timedelta(days=1)).isoformat(),
            )
            habits = habit_suggestions(
                past,
                [x.title for x in todos] + [x.title for x in missed],
                history,
                today_rows,
                [*busy, *(c.slot for c in [*free, *overdue] if c.slot)],  # type: ignore[list-item]
                now,
                settings.default_todo_minutes,
                str(tz),
                t,
            )

        messages = await self._svc.commits.messages_on(user_id, day) if for_app else []
        matches = commit_match_suggestions(todos, messages, t) if messages else []
        # 같은 할 일에 여러 종류가 겹치면 앞 종류(지난 마감 > 빈 칸 > 커밋)만 남긴다.
        seen: set[str] = set()
        unique: list[SuggestionCandidate] = []
        for c in [*overdue, *free, *habits, *matches]:
            if c.todo_id not in seen:
                seen.add(c.todo_id)
                unique.append(c)
        return unique


@dataclass(frozen=True)
class _Apply:
    """검사를 마친 적용 하나."""

    suggestion: Suggestion
    index: int
    action: SuggestionAction
    patch: dict[str, Any]
    current: TodoSnapshot | None  # add(습관)면 아직 없다


class ApplySuggestionUseCase:
    def __init__(self, svc: SuggestionService) -> None:
        self._svc = svc

    async def execute(
        self,
        user_id: str,
        suggestion_id: str,
        action_index: int | None = None,
        now: datetime | None = None,
        action_code: str | None = None,
        override: dict[str, Any] | None = None,
    ) -> Suggestion:
        """`action_code` 로 고른다(학습으로 버튼 순서가 바뀔 수 있어 위치보다 안전하다).

        둘 다 주면 그 위치의 code 가 같아야 한다 — 오래된 화면의 위치로 다른 행동을 적용하지 않게.
        `override`(메신저)는 이번 적용에서만 행동의 값을 바꾼다(저장된 payload 는 그대로).
        """
        prepared = await self.check(
            user_id, suggestion_id, action_index, now, action_code, override
        )
        return await self.run(prepared, now)

    async def check(
        self,
        user_id: str,
        suggestion_id: str,
        action_index: int | None = None,
        now: datetime | None = None,
        action_code: str | None = None,
        override: dict[str, Any] | None = None,
    ) -> _Apply:
        """적용할 수 있는지만 본다 — 아무것도 바꾸지 않는다."""
        suggestion = await _get(self._svc.repo, user_id, suggestion_id)
        if suggestion.status != "shown":
            raise AiSuggestionActionInvalidException("Suggestion is not open.")
        actions = suggestion.actions
        if action_code is not None:
            index = next((i for i, a in enumerate(actions) if a.code == action_code), None)
            if index is None or (action_index is not None and action_index != index):
                raise AiSuggestionActionInvalidException("Unknown action.")
            action_index = index
        if action_index is None:
            action_index = 0
        if not 0 <= action_index < len(actions):
            raise AiSuggestionActionInvalidException("Unknown action.")
        action = actions[action_index]
        patch = {**action.patch, **(override or {})}

        current = None
        if action.code == "add":
            title = normalize_title(patch["title"])
            todos = await self._svc.todos.list_on(user_id, suggestion.date_key)
            if any(normalize_title(x.title) == title for x in todos):
                raise AiSuggestionActionInvalidException("The todo is already there.")
        else:
            current = await self._svc.todos.get(user_id, suggestion.todo_id)
            if current is None:
                raise AiSuggestionNotFoundException("The todo no longer exists.")
            # 내려놓기(옛 행) — 반복 회차는 휴지통으로 보낼 수 없다.
            if action.code == "drop" and current.recurring:
                raise AiSuggestionActionInvalidException("Recurring todos cannot be dropped.")
            # 추천을 본 뒤 끝냈거나 오늘 이후로 옮긴 일은 끌어오지 않는다.
            if (
                suggestion.kind == "overdue"
                and action.code in MOVE_CODES
                and (
                    not current.is_open
                    or (current.due_date_key or current.date_key) >= suggestion.date_key
                )
            ):
                raise AiSuggestionActionInvalidException("The todo is no longer overdue.")
        if action.code in _SLOT_ACTIONS:
            await self._check_slot_still_free(
                user_id, suggestion, now or datetime.now(UTC), patch
            )
        return _Apply(suggestion, action_index, action, patch, current)

    async def run(
        self, prepared: _Apply, now: datetime | None = None, batch: str | None = None
    ) -> Suggestion:
        suggestion, action, patch = prepared.suggestion, prepared.action, prepared.patch
        user_id = suggestion.user_id
        _, tz = await self._svc.context(user_id)
        applied: dict[str, Any]
        if action.code == "add":
            applied = await self._add(suggestion, patch, tz, now)
        elif action.code == "drop":
            # 내려놓기 — 휴지통으로(30일 안에 되살릴 수 있다).
            await self._svc.todos.delete(user_id, suggestion.todo_id)
            applied = {"todo_id": suggestion.todo_id, "previous": {}, "dropped": True}
        else:
            assert prepared.current is not None
            previous = _previous_values(prepared.current, patch)
            result_id = await self._svc.todos.apply_patch(
                user_id, suggestion.todo_id, patch, source=_source(suggestion)
            )
            # 적용 후 값 — 되돌리기 때 지금 값과 비교해 그사이 사용자가 또 고쳤으면 덮지 않는다.
            applied_todo = await self._svc.todos.get(user_id, result_id)
            after = _previous_values(applied_todo, patch) if applied_todo else None
            applied = {"todo_id": result_id, "previous": previous, "after": after}
        saved = await self._svc.repo.save(
            replace(
                suggestion,
                status="applied",
                applied={**applied, "action_index": prepared.index},
                updated_at=datetime.now(UTC),
            )
        )
        await self._svc.record(
            saved,
            "sugg_applied",
            tz,
            now,
            action=action.code,
            todo_id=applied["todo_id"],
            **({"batch": batch} if batch else {}),
        )
        return saved

    async def _add(
        self, suggestion: Suggestion, patch: dict[str, Any], tz: ZoneInfo, now: datetime | None
    ) -> dict[str, Any]:
        """습관 — 할 일을 만든다. 되돌리기는 만든 것을 지운다."""
        user_id = suggestion.user_id
        start = datetime.fromisoformat(patch["start_time"])
        end = datetime.fromisoformat(patch["end_time"])
        todo_id = await self._svc.todos.create(
            user_id,
            patch["title"],
            patch["date_key"],
            start,
            end,
            patch["timezone"],
            origin=suggestion.payload.get("origin"),
            tags=patch.get("tags"),
        )
        created = await self._svc.todos.get(user_id, todo_id)
        assert created is not None
        # 앱이 정한 시각 — 이대로 끝내도 "평소 하던 시간" 증거가 되지 않게 출처를 남긴다.
        await self._svc.learning.record(
            user_id,
            "todo_retimed",
            event_context(tz, now),
            {
                "hour": start.astimezone(tz).hour,
                "minutes": int((end - start).total_seconds() // 60),
                "tag": created.tag,
                "source": _source(suggestion),
            },
            todo_id=todo_id,
        )
        return {
            "todo_id": todo_id,
            "previous": {},
            "created": True,
            "after": _all_values(created),
        }

    async def _check_slot_still_free(
        self,
        user_id: str,
        suggestion: Suggestion,
        now: datetime,
        patch: dict[str, Any],
    ) -> None:
        """추천을 만든 뒤 지나갔거나 다른 일이 들어온 칸이면 적용하지 않는다.

        다시 불러 새 칸을 받게 한다.
        """
        start = datetime.fromisoformat(patch["start_time"])
        end = datetime.fromisoformat(patch["end_time"])
        if start < now:
            raise AiSuggestionActionInvalidException("The slot has passed.")
        todos = await self._svc.todos.list_on(user_id, suggestion.date_key)
        if any(
            t.is_timed and t.id != suggestion.todo_id and t.start_time < end and start < t.end_time  # type: ignore[operator]
            for t in todos
        ):
            raise AiSuggestionActionInvalidException("The slot is no longer free.")


class UndoSuggestionUseCase:
    def __init__(self, svc: SuggestionService) -> None:
        self._svc = svc

    async def execute(self, user_id: str, suggestion_id: str) -> Suggestion:
        """적용한 것을 이전 값으로 되돌리고 추천을 다시 보이게 한다.

        적용 뒤 사용자가 그 할 일을 또 고쳤거나 지웠으면 409 AI_SUGGESTION_STALE — 제안 되돌리기와
        같이 사용자 편집을 덮지 않는다(추천은 applied 그대로).
        """
        return await self.run(await self.check(user_id, suggestion_id))

    async def check(self, user_id: str, suggestion_id: str) -> Suggestion:
        """되돌릴 수 있는지만 본다 — 아무것도 바꾸지 않는다."""
        suggestion = await _get(self._svc.repo, user_id, suggestion_id)
        applied = suggestion.applied
        if suggestion.status != "applied" or not applied:
            raise AiSuggestionActionInvalidException("Suggestion is not applied.")
        # 적용 후 값을 남기기 전에 적용한 추천은 예전처럼 비교 없이
        after = applied.get("after")
        if not applied.get("dropped") and after is not None:
            todo_id = applied["todo_id"]
            current = await self._svc.todos.get(user_id, todo_id)
            values = _all_values if applied.get("created") else _previous_values
            if current is None or not _same_values(values(current, after), after):
                raise AiSuggestionStaleException(
                    "The todo changed after the suggestion was applied.",
                    details=[{"todoId": todo_id}],
                )
        return suggestion

    async def run(self, suggestion: Suggestion, batch: str | None = None) -> Suggestion:
        applied = suggestion.applied
        assert applied is not None
        user_id, todo_id = suggestion.user_id, applied["todo_id"]
        if applied.get("created"):
            await self._svc.todos.delete(user_id, todo_id)
        elif applied.get("dropped"):
            # 휴지통에서 이미 직접 되살렸으면(휴지통엔 없지만 할 일은 있음) 추천만 되돌린다.
            if not await self._svc.todos.restore(user_id, todo_id) and (
                await self._svc.todos.get(user_id, todo_id) is None
            ):
                raise AiSuggestionNotFoundException("The todo is no longer in the trash.")
        else:
            await self._svc.todos.apply_patch(
                user_id,
                todo_id,
                applied["previous"],
                observe=False,  # 되돌림은 sugg_undone 으로만 남긴다
            )
        # 적용이 남긴 할 일 기록(옮김·시간 정함·끝냄)을 지운다 — 되돌린 변경을 세지 않게.
        await self._svc.learning.forget_source(user_id, _source(suggestion))
        saved = await self._svc.repo.save(
            replace(suggestion, status="shown", applied=None, updated_at=datetime.now(UTC))
        )
        _, tz = await self._svc.context(user_id)
        extra: dict[str, Any] = {"batch": batch} if batch else {}
        await self._svc.record(saved, "sugg_undone", tz, **extra)
        return saved


class ApplySuggestionsBatchUseCase:
    """여러 추천에 같은 행동을 적용한다. 요청 트랜잭션 하나라 하나라도 실패하면 전부 롤백된다.

    모두 먼저 검사하고 나서 바꾼다.
    """

    def __init__(self, svc: SuggestionService) -> None:
        self._svc = svc
        self._one = ApplySuggestionUseCase(svc)

    async def execute(
        self,
        user_id: str,
        suggestion_ids: list[str],
        action_code: str,
        now: datetime | None = None,
    ) -> list[Suggestion]:
        rows = await _lock(self._svc.repo, user_id, suggestion_ids)
        # 옛 내려놓기 행 둘이 같은 할 일이면 앞 건이 지운 뒤 뒤 건이 실패한다 — 지우기 전에 거절.
        if action_code == "drop" and len({r.todo_id for r in rows}) < len(rows):
            raise AiSuggestionActionInvalidException("Duplicate todo in batch.")
        for sid in suggestion_ids:
            await self._one.check(user_id, sid, now=now, action_code=action_code)
        batch = generate_id("batch")
        out: list[Suggestion] = []
        for sid in suggestion_ids:
            # 다시 검사 — 묶음의 앞 건이 같은 칸·할 일을 가져갔을 수 있다.
            prepared = await self._one.check(user_id, sid, now=now, action_code=action_code)
            out.append(await self._one.run(prepared, now, batch))
        return out


class UndoSuggestionsBatchUseCase:
    """여러 추천을 한 번에 되돌린다 — 하나라도 안 되면 아무것도 바뀌지 않는다."""

    def __init__(self, svc: SuggestionService) -> None:
        self._svc = svc
        self._one = UndoSuggestionUseCase(svc)

    async def execute(self, user_id: str, suggestion_ids: list[str]) -> list[Suggestion]:
        rows = await _lock(self._svc.repo, user_id, suggestion_ids)
        if any(r.status != "applied" or not r.applied for r in rows):
            raise AiSuggestionActionInvalidException("Suggestion is not applied.")
        todo_ids = Counter((r.applied or {}).get("todo_id") for r in rows)
        for r in rows:
            # 같은 할 일을 두 번 바꾼 묶음은 뒤 건을 되돌려야 앞 건을 볼 수 있다 — 차례에서 검사.
            if todo_ids[(r.applied or {}).get("todo_id")] == 1:
                await self._one.check(user_id, r.id)
        batch = generate_id("batch")
        done: dict[str, Suggestion] = {}
        # 적용의 반대 순서. 만든 할 일을 지우는 것(습관)은 맨 뒤.
        created = {r.id for r in rows if (r.applied or {}).get("created")}
        for sid in sorted(reversed(suggestion_ids), key=lambda x: x in created):
            done[sid] = await self._one.run(await self._one.check(user_id, sid), batch)
        return [done[sid] for sid in suggestion_ids]


class DismissSuggestionUseCase:
    def __init__(self, svc: SuggestionService) -> None:
        self._svc = svc

    async def execute(
        self, user_id: str, suggestion_id: str, reason: str | None = None
    ) -> Suggestion:
        """넘기기 — 같은 날 같은 (종류, 할 일) 추천은 다시 나오지 않는다.

        reason(not_now | not_needed | wrong_time)은 학습 무게를 바꾸고, `not_needed` 는 행에도 남아
        그 할 일(습관)을 30일 동안 내지 않는다.
        """
        suggestion = await _get(self._svc.repo, user_id, suggestion_id)
        if suggestion.status == "dismissed":
            return suggestion  # 두 번 눌러도 한 번만 기록
        if suggestion.status == "applied":
            if not (suggestion.applied or {}).get("dropped"):
                raise AiSuggestionActionInvalidException("Undo before dismissing.")
            # 내려놓은 할 일이 영구 삭제되면 되돌릴 수 없다 — 닫기만 한다(받아들인 것이라 넘김으로
            # 기록하지 않는다).
            return await self._svc.repo.save(
                replace(suggestion, status="dismissed", updated_at=datetime.now(UTC))
            )
        payload = suggestion.payload
        if reason:
            payload = {**payload, "dismiss_reason": reason}
        saved = await self._svc.repo.save(
            replace(
                suggestion, status="dismissed", payload=payload, updated_at=datetime.now(UTC)
            )
        )
        _, tz = await self._svc.context(user_id)
        await self._svc.record(saved, "sugg_dismissed", tz, reason=reason)
        return saved


async def _get(repo: ISuggestionRepository, user_id: str, suggestion_id: str) -> Suggestion:
    # 행을 잠근다 — 적용·되돌리기·넘기기를 동시에 두 번 눌러도 상태 판정이 한 번씩만 통과한다.
    suggestion = await repo.find_by_id(suggestion_id, user_id, for_update=True)
    if suggestion is None:
        raise AiSuggestionNotFoundException()
    return suggestion


async def _lock(
    repo: ISuggestionRepository, user_id: str, suggestion_ids: list[str]
) -> list[Suggestion]:
    """묶음의 행을 id 순으로 잠근다 — 겹치는 묶음끼리 교착하지 않게."""
    return [await _get(repo, user_id, sid) for sid in sorted(suggestion_ids)]


def _source(suggestion: Suggestion) -> str:
    """적용이 남긴 학습 기록의 출처 — 되돌리면 이 출처의 기록을 지운다."""
    return f"suggestion:{suggestion.id}"


def _payload(c: SuggestionCandidate) -> dict[str, Any]:
    return {
        **({"origin": c.origin} if c.origin else {}),
        "title": c.title,
        "reason": c.reason,
        "reason_code": c.reason_code,
        "learned": c.learned,
        "tag": c.tag,
        "slot": (
            {"start": c.slot[0].isoformat(), "end": c.slot[1].isoformat()} if c.slot else None
        ),
        "actions": [{"label": a.label, "patch": a.patch, "code": a.code} for a in c.actions],
    }


def _same_values(current: dict[str, Any], expected: dict[str, Any]) -> bool:
    """`_previous_values` 모양 두 값이 같은지 — 시각은 표기가 달라도 같은 순간이면 같다."""
    for key, value in expected.items():
        now = current.get(key)
        if key in ("start_time", "end_time") and now is not None and value is not None:
            if datetime.fromisoformat(now) != datetime.fromisoformat(value):
                return False
        elif now != value:
            return False
    return True


def _all_values(todo: TodoSnapshot, _: object = None) -> dict[str, Any]:
    """만든 할 일 전체 — 사용자가 무엇이든 고쳤으면 되돌리기(삭제)를 거절하려고 견준다."""
    fields = ("date_key", "due_date_key", "status", "start_time", "end_time", "timezone")
    return {
        **_previous_values(todo, dict.fromkeys(fields)),
        "title": todo.title,
        "description": todo.description,
        "tags": list(todo.tags),
        "calendar_id": todo.calendar_id,
        "recurring": todo.recurring,
    }


def _previous_values(todo: TodoSnapshot, patch: dict[str, Any]) -> dict[str, Any]:
    """patch 가 바꾸는 필드의 지금 값 — 되돌리기는 이 값을 같은 규칙으로 다시 쓴다."""

    def iso(v: datetime | None) -> str | None:
        return v.isoformat() if v else None

    current = {
        "date_key": todo.date_key,
        "due_date_key": todo.due_date_key,
        "status": todo.status,
        "start_time": iso(todo.start_time),
        "end_time": iso(todo.end_time),
        "timezone": todo.timezone,
    }
    return {k: current[k] for k in patch if k in current}
