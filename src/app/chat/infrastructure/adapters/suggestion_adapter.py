"""chat 포트 → 규칙 기반 추천. 앱의 추천 유스케이스를 그대로 쓰고, 지난 빈 칸만 다시 잡는다."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.ai.application.ports import TodoPort
from app.ai.application.use_cases.suggestions import (
    ApplySuggestionUseCase,
    DismissSuggestionUseCase,
    GetSuggestionsUseCase,
    SuggestionService,
    UndoSuggestionUseCase,
)
from app.ai.domain.exceptions.exceptions import AiSuggestionNotFoundException
from app.ai.domain.models.suggestion import Suggestion, SuggestionCandidate
from app.chat.application.ports import (
    AppliedSuggestion,
    ChatSuggestion,
    ChatTodoPort,
    SlotUnavailableError,
)
from app.settings.domain.models.preferences import parse_hhmm
from app.settings.domain.models.user_settings import UserSettings

_ACTION = {"free_slot": "schedule", "overdue": "to_today"}
_MIN_CLIPPED = timedelta(minutes=5)


def _slot(s: Suggestion) -> tuple[datetime, datetime] | None:
    slot = s.payload.get("slot")
    if not slot:
        return None
    return datetime.fromisoformat(slot["start"]), datetime.fromisoformat(slot["end"])


class ChatSuggestionAdapter:
    def __init__(
        self,
        svc: SuggestionService,
        get_uc: GetSuggestionsUseCase,
        apply_uc: ApplySuggestionUseCase,
        dismiss_uc: DismissSuggestionUseCase,
        undo_uc: UndoSuggestionUseCase,
        todos: TodoPort,
        chat_todos: ChatTodoPort,
    ) -> None:
        self._svc = svc
        self._get = get_uc
        self._apply = apply_uc
        self._dismiss = dismiss_uc
        self._undo = undo_uc
        self._todos = todos
        self._chat_todos = chat_todos

    async def pick(
        self,
        user_id: str,
        day: date,
        now: datetime,
        until: datetime,
        exclude_todo_ids: set[str],
    ) -> ChatSuggestion | None:
        def show(candidates: list[SuggestionCandidate]) -> SuggestionCandidate | None:
            # "지금부터 until 까지 비어 있어요" 와 어긋나는 칸(구간 밖)은 보여 주지 않는다.
            open_ = [
                c
                for c in candidates
                if c.todo_id not in exclude_todo_ids and (c.slot is None or c.slot[1] <= until)
            ]
            for kind in _ACTION:  # 빈 칸 먼저, 없으면 지난 마감
                for c in open_:
                    if c.kind == kind:
                        return c
            return None

        found = await self._get.execute(user_id, day, now=now, show=show, until=until)
        if not found:
            return None
        s = found[0]
        return ChatSuggestion(s.id, s.kind, s.todo_id, s.payload["title"], _slot(s))

    async def apply(
        self,
        user_id: str,
        suggestion_id: str,
        now: datetime,
        shown: tuple[datetime, datetime] | None,
        until: datetime,
    ) -> AppliedSuggestion:
        # 행을 잠근 채 지금 값을 다시 보고, 칸을 맞춰 적용한다.
        s = await self._svc.repo.find_by_id(suggestion_id, user_id, for_update=True)
        if s is None:
            raise AiSuggestionNotFoundException()
        if s.status != "shown":
            raise SlotUnavailableError("already")  # 앱에서 이미 적용했거나 넘겼다
        settings, tz = await self._svc.context(user_id)
        await self._check_still_open(user_id, s, now.astimezone(tz).date())
        slot = None
        if s.kind == "free_slot":
            slot = shown or _slot(s)
            if slot is not None:
                slot = await self._fit(user_id, s, slot, now, until, settings, tz)
        else:
            await self._move_to_today(user_id, s, now.astimezone(tz).date())
        applied = await self._apply.execute(
            user_id, suggestion_id, now=now, action_code=_ACTION[s.kind]
        )
        return _result(applied, slot)

    async def _check_still_open(self, user_id: str, s: Suggestion, today: date) -> None:
        """메시지를 보낸 뒤 사용자가 지웠거나 끝냈거나 이미 잡았으면 덮어쓰지 않는다."""
        todo = await self._todos.get(user_id, s.todo_id)
        # "이후 모두 삭제" 한 반복 회차는 할 일 포트가 아직 있다고 보므로 따로 확인한다.
        if todo is None or await self._chat_todos.get(user_id, s.todo_id) is None:
            raise SlotUnavailableError("deleted")
        if s.kind == "free_slot":
            handled = todo.start_time is not None
        else:
            handled = (todo.due_date_key or todo.date_key) >= today.isoformat()
        if todo.status in ("done", "cancelled") or handled:
            raise SlotUnavailableError("already")

    async def _move_to_today(self, user_id: str, s: Suggestion, today: date) -> None:
        """'오늘로' 는 누른 날의 오늘 — 어제 만든 추천이면 값을 다시 만든다."""
        iso = today.isoformat()
        actions = [
            {**a, "patch": {k: iso for k in a["patch"]}} if a.get("code") == "to_today" else a
            for a in s.payload.get("actions", [])
        ]
        if actions != s.payload.get("actions", []):
            await self._svc.repo.update_payload_if_shown(
                s.id, user_id, {**s.payload, "actions": actions}
            )

    async def _fit(
        self,
        user_id: str,
        s: Suggestion,
        slot: tuple[datetime, datetime],
        now: datetime,
        until: datetime,
        settings: UserSettings,
        tz: ZoneInfo,
    ) -> tuple[datetime, datetime]:
        """칸이 지났으면 같은 길이로 지금부터(빈 구간 끝까지 줄여 잡은
        칸은 그 끝까지만).
        겹치거나 일하는 시간·그날을 넘으면 거절한다."""
        start, end = slot
        if start < now:
            local = now.astimezone(tz)
            new_start = local.replace(second=0, microsecond=0)
            if new_start < local:
                new_start += timedelta(minutes=1)
            new_end = new_start + (end - start)
            # 빈 구간 끝까지 줄여 잡았던 칸이면 늦게 눌러도 그 끝을 넘지 않는다.
            if end == until and until - new_start >= _MIN_CLIPPED:
                new_end = min(new_end, until.astimezone(tz))
            start, end = new_start, new_end
            _check_work_hours(settings, date.fromisoformat(s.date_key), tz, start, end)
        for t in await self._todos.list_on(user_id, s.date_key):
            if t.id == s.todo_id or t.start_time is None or t.end_time is None:
                continue
            if t.status != "cancelled" and t.start_time < end and start < t.end_time:
                raise SlotUnavailableError("slot_taken")
        if (start, end) != _slot(s):
            iso = {"start": start.isoformat(), "end": end.isoformat()}
            patch = {"start_time": iso["start"], "end_time": iso["end"], "timezone": str(tz)}
            actions = [
                {**a, "patch": patch} if a.get("code") == "schedule" else a
                for a in s.payload.get("actions", [])
            ]
            payload = {**s.payload, "slot": iso, "actions": actions}
            await self._svc.repo.update_payload_if_shown(s.id, user_id, payload)
        return start, end

    async def dismiss(self, user_id: str, suggestion_id: str) -> None:
        await self._dismiss.execute(user_id, suggestion_id)

    async def undo(self, user_id: str, suggestion_id: str) -> AppliedSuggestion:
        before = await self._svc.repo.find_by_id(suggestion_id, user_id, for_update=True)
        if before is None:
            raise AiSuggestionNotFoundException()
        await self._undo.execute(user_id, suggestion_id)
        return _result(before, None)


def _check_work_hours(
    settings: UserSettings, day: date, tz: ZoneInfo, start: datetime, end: datetime
) -> None:
    hours = settings.work_schedule.hours_on(day)
    if hours is None or end > datetime.combine(day, parse_hhmm(hours.end), tz):
        raise SlotUnavailableError("slot_over")


def _result(s: Suggestion, slot: tuple[datetime, datetime] | None) -> AppliedSuggestion:
    applied = s.applied or {}
    dates = {s.date_key}
    for side in ("previous", "after"):
        value = (applied.get(side) or {}).get("date_key")
        if value:
            dates.add(value)
    return AppliedSuggestion(applied.get("todo_id") or s.todo_id, sorted(dates), slot)
