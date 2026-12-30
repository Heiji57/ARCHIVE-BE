"""행동 학습 — 기록 남기기, 통계(모델) 꺼내기, 지우기.

- 학습을 끄면(`ai_settings.learning_enabled = false`) 기록을 남기지 않고 모델도 쓰지 않는다.
- 통계는 `ai_user_models` 에 캐시한다. 캐시 키 = 계산할 때 본 기록 서명(건수:마지막 id) + 지금
  시간대 시작(`cache_key`) — 기록이 늘었거나 지워졌거나 시간대가 바뀌면 최근 `EVENT_RETENTION_DAYS`
  기록으로 다시 계산한다. 추천 반응은 시간대 시작 전 것만 순위에 쓴다(`build_model(cutoff=)` — 같은
  시간대 안에서 남은 추천이 흔들리지 않게). 서명은 기록보다 **먼저** 읽는다 — 그 사이 들어온
  기록은 다음에 서명이 달라 다시 계산된다(놓치지 않음). 기록을 남길 때 캐시 행을 건드리지 않아
  동시 요청끼리 행 잠금·교착이 없다. 저장은 사용자별 잠금 안에서 서명을 다시 보고 달라졌으면
  건너뛴다 — 계산하는 사이 `DELETE /ai/learning` 이 커밋돼도 지운 기록의 통계를 되살리지 않는다.
  `_MAX_AGE` 가 지나도 다시 계산한다.
- 추천·제안 적용이 바꾼 할 일 기록에는 `source` 를 붙이고, 되돌리면 그 기록을 지운다.
- 끝낸 할 일을 다시 열면 그날 직접 끝낸 기록을 지운다(실수로 눌렀다 푼 것은 세지 않는다).
"""

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.ai.domain.models.learning import (
    EVENT_RETENTION_DAYS,
    BehaviorEvent,
    BehaviorEventType,
    BehaviorModel,
    LearningMetrics,
)
from app.ai.domain.models.snapshots import TodoSnapshot
from app.ai.domain.repositories.repository import IAiSettingsRepository, IBehaviorRepository
from app.ai.domain.services.behavior_model import build_model, learning_metrics
from app.ai.domain.services.suggestion_ranker import context_of, slot_start

_MAX_AGE = timedelta(hours=6)
_METRICS_DAYS = 30


@dataclass(frozen=True)
class EventContext:
    """기록 한 건을 남길 때의 사용자 시각."""

    now: datetime  # UTC
    tz: ZoneInfo

    @property
    def local(self) -> datetime:
        return self.now.astimezone(self.tz)

    @property
    def day(self) -> str:
        return self.local.date().isoformat()

    @property
    def ctx(self) -> dict[str, str]:
        return context_of(self.local)


class LearningService:
    def __init__(self, repo: IBehaviorRepository, settings_repo: IAiSettingsRepository) -> None:
        self._repo = repo
        self._settings_repo = settings_repo
        self._enabled: dict[str, bool] = {}

    async def enabled(self, user_id: str) -> bool:
        if user_id not in self._enabled:
            settings = await self._settings_repo.find(user_id)
            self._enabled[user_id] = settings.learning_enabled if settings else True
        return self._enabled[user_id]

    async def record(
        self,
        user_id: str,
        type_: BehaviorEventType,
        at: EventContext,
        data: dict[str, Any],
        todo_id: str | None = None,
    ) -> None:
        if not await self.enabled(user_id):
            return
        await self._repo.add_event(
            user_id, BehaviorEvent(type=type_, created_at=at.now, todo_id=todo_id, data=data)
        )

    async def forget_source(
        self, user_id: str, source: str, todo_ids: list[str] | None = None
    ) -> None:
        """되돌린 적용이 남긴 할 일 기록(옮김·시간 정함·끝냄)을 지운다 — 되돌린 변경을 세지 않게.

        학습을 껐어도 지운다(켜 둔 동안 남긴 기록일 수 있다)."""
        await self._repo.delete_by_source(user_id, source, todo_ids)

    async def model(self, user_id: str, local_now: datetime) -> BehaviorModel | None:
        """학습을 껐으면 None. `local_now` = 사용자 tz 의 지금(aware).

        기록 서명이나 시간대가 바뀌었거나 오래됐으면 다시 계산해 저장한다."""
        if not await self.enabled(user_id):
            return None
        now = local_now.astimezone(UTC)
        cutoff = slot_start(local_now)
        signature = await self._repo.event_signature(user_id)  # 기록보다 먼저
        key = cache_key(signature, cutoff)
        cached = await self._repo.find_model(user_id)
        if cached is not None:
            model, computed_at, seen = cached
            if seen == key and now - computed_at < _MAX_AGE:
                return model
        # 보관 기간도 시간대 시작 기준 — 같은 시간대 안에서 다시 계산해도 같은 통계.
        events = await self._repo.list_events_since(
            user_id, cutoff - timedelta(days=EVENT_RETENTION_DAYS)
        )
        model = build_model(events, now, local_now.date(), cutoff=cutoff)
        await self._repo.save_model(user_id, model, now, key, signature)
        return model

    async def metrics(self, user_id: str, local_now: datetime) -> LearningMetrics:
        enabled = await self.enabled(user_id)
        model = await self.model(user_id, local_now) if enabled else None
        events = await self._repo.list_events_since(
            user_id, local_now.astimezone(UTC) - timedelta(days=_METRICS_DAYS)
        )
        return learning_metrics(events, enabled, ready=bool(model and model.can_rank))

    async def reset(self, user_id: str) -> None:
        await self._repo.reset(user_id)

    async def todo_changed(
        self,
        user_id: str,
        before: TodoSnapshot,
        after: TodoSnapshot,
        at: EventContext,
        source: str | None = None,
    ) -> None:
        """할 일 하나를 고친 뒤 — 끝냄, 날짜 옮김, 시간 정함·옮김을 기록한다.

        source = 추천·제안 적용이 바꾼 것("suggestion:{id}" | "proposal:{id}").
        """
        if not await self.enabled(user_id):
            return
        if before.status == "done" and after.status != "done":
            # 다시 열었다 — 그날 직접 끝낸 기록은 없던 일로(실수로 눌렀다 푼 것은 세지 않고, 여러 번
            # 눌러도 한 번). 추천·제안 적용이 남긴 끝냄은 그 적용을 되돌릴 때 지운다.
            await self._repo.delete_done(user_id, after.id, at.day)
        tag = after.tag
        origin = {"source": source} if source else {}
        minutes = (
            int((after.end_time - after.start_time).total_seconds() // 60)  # type: ignore[operator]
            if after.is_timed
            else None
        )
        if after.status == "done" and before.status != "done":
            hour: int | None = None
            if after.start_time:
                hour = after.start_time.astimezone(at.tz).hour
            elif after.date_key == at.day:
                hour = at.local.hour
            # 지난 날짜의 시각 없는 일은 언제 했는지 모른다 — 체크한 시각을 배우지 않는다.
            await self.record(
                user_id,
                "todo_done",
                at,
                {
                    "hour": hour,
                    "minutes": minutes,
                    "tag": tag,
                    "day": at.day,
                    **origin,
                },
                todo_id=after.id,
            )
            return  # 끝내면서 바꾼 날짜·시간은 "옮김" 이 아니다
        if not after.is_open:
            return
        if after.date_key != before.date_key:
            await self.record(
                user_id,
                "todo_moved",
                at,
                {"from": before.date_key, "to": after.date_key, "tag": tag, **origin},
                todo_id=after.id,
            )
        if after.is_timed and _clock(after, at.tz) != _clock(before, at.tz):
            # 날짜만 옮기면 시각(벽시계)은 그대로라 "시간을 정함" 이 아니다.
            await self.record(
                user_id,
                "todo_retimed",
                at,
                {
                    "hour": after.start_time.astimezone(at.tz).hour,  # type: ignore[union-attr]
                    "minutes": minutes,
                    "tag": tag,
                    **origin,
                },
                todo_id=after.id,
            )


def cache_key(signature: str, cutoff: datetime) -> str:
    """캐시 키 — 기록 서명 + 시간대 시작(epoch 초). 시간대가 바뀌면 다시 계산한다."""
    return f"{signature}@{int(cutoff.timestamp())}"


def _clock(todo: TodoSnapshot, tz: ZoneInfo) -> time | None:
    """사용자 tz 벽시계 시작 시각(시간 없는 할 일이면 None)."""
    return todo.start_time.astimezone(tz).time() if todo.is_timed and todo.start_time else None


def event_context(tz: ZoneInfo, now: datetime | None = None) -> EventContext:
    return EventContext(now=(now or datetime.now(UTC)).astimezone(UTC), tz=tz)
