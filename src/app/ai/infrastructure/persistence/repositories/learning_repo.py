from datetime import datetime

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.domain.models.learning import VISIBILITY_EVENTS, BehaviorEvent, BehaviorModel
from app.ai.domain.repositories.repository import IBehaviorRepository
from app.ai.infrastructure.persistence.models.learning_model import (
    AiBehaviorEventModel,
    AiUserModelModel,
)
from app.shared.domain.utils.id import generate_id

# 사용자별 통계 저장·지우기 순서를 정하는 트랜잭션 잠금(pg_advisory_xact_lock 두 키 형식).
_LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtext('ai_user_models'), hashtext(:user_id))")


class BehaviorRepository(IBehaviorRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_event(self, user_id: str, event: BehaviorEvent) -> None:
        self._session.add(
            AiBehaviorEventModel(
                id=generate_id("bev"),
                user_id=user_id,
                type=event.type,
                todo_id=event.todo_id,
                data=event.data,
                created_at=event.created_at,
            )
        )

    async def event_signature(self, user_id: str) -> str:
        await self._session.flush()
        count, last = (
            await self._session.execute(
                select(func.count(), func.max(AiBehaviorEventModel.id)).where(
                    AiBehaviorEventModel.user_id == user_id,
                    AiBehaviorEventModel.type.not_in(VISIBILITY_EVENTS),
                )
            )
        ).one()
        return f"{count}:{last or ''}"

    async def delete_by_source(
        self, user_id: str, source: str, todo_ids: list[str] | None = None
    ) -> None:
        await self._mark_done_at_app_time(user_id, source, todo_ids)
        stmt = delete(AiBehaviorEventModel).where(
            AiBehaviorEventModel.user_id == user_id,
            AiBehaviorEventModel.data["source"].astext == source,
        )
        if todo_ids is not None:
            stmt = stmt.where(AiBehaviorEventModel.todo_id.in_(todo_ids))
        await self._session.execute(stmt)

    async def _mark_done_at_app_time(
        self, user_id: str, source: str, todo_ids: list[str] | None
    ) -> None:
        """지울 적용이 정한 시각 그대로 사용자가 끝낸 기록에 `app_time` 을 붙인다.

        시각을 정한 기록(출처 붙은 retimed)이 지워지면 모델은 그 뒤의 끝냄을 '사용자가 정한 시각'
        으로 착각한다 — 앱이 고른 칸이 '평소 시간' 이 되지 않게 끝냄에 표시를 남긴다. 사용자가 그
        뒤 시각을 직접 옮겼으면 그 다음 끝냄은 사용자 시각이라 표시하지 않는다."""
        cond = [
            AiBehaviorEventModel.user_id == user_id,
            AiBehaviorEventModel.type == "todo_retimed",
            AiBehaviorEventModel.data["source"].astext == source,
            AiBehaviorEventModel.todo_id.is_not(None),
        ]
        if todo_ids is not None:
            cond.append(AiBehaviorEventModel.todo_id.in_(todo_ids))
        rows = (
            await self._session.execute(
                select(AiBehaviorEventModel.todo_id, func.min(AiBehaviorEventModel.created_at))
                .where(*cond)
                .group_by(AiBehaviorEventModel.todo_id)
            )
        ).all()
        firsts: dict[str, datetime] = {str(todo_id): at for todo_id, at in rows}
        if not firsts:
            return
        later = (
            await self._session.execute(
                select(AiBehaviorEventModel)
                .where(
                    AiBehaviorEventModel.user_id == user_id,
                    AiBehaviorEventModel.todo_id.in_(list(firsts)),
                    AiBehaviorEventModel.type.in_(("todo_retimed", "todo_done")),
                    AiBehaviorEventModel.created_at >= min(firsts.values()),
                )
                .order_by(AiBehaviorEventModel.created_at, AiBehaviorEventModel.id)
            )
        ).scalars()
        app_timed: set[str] = set()
        for row in later:
            todo_id, data = str(row.todo_id), dict(row.data or {})
            if row.created_at < firsts[todo_id]:
                continue
            if row.type == "todo_retimed":
                if data.get("source"):
                    app_timed.add(todo_id)
                else:
                    app_timed.discard(todo_id)
            elif todo_id in app_timed and not data.get("source") and not data.get("app_time"):
                row.data = {**data, "app_time": True}  # 새 dict — JSONB 변경 추적

    async def delete_done(self, user_id: str, todo_id: str, day: str) -> None:
        await self._session.execute(
            delete(AiBehaviorEventModel).where(
                AiBehaviorEventModel.user_id == user_id,
                AiBehaviorEventModel.type == "todo_done",
                AiBehaviorEventModel.todo_id == todo_id,
                AiBehaviorEventModel.data["day"].astext == day,
                AiBehaviorEventModel.data["source"].astext.is_(None),
            )
        )

    async def list_events_since(self, user_id: str, since: datetime) -> list[BehaviorEvent]:
        result = await self._session.execute(
            select(AiBehaviorEventModel)
            .where(
                AiBehaviorEventModel.user_id == user_id,
                AiBehaviorEventModel.created_at >= since,
            )
            .order_by(AiBehaviorEventModel.created_at, AiBehaviorEventModel.id)
        )
        return [
            BehaviorEvent(
                type=m.type,  # type: ignore[arg-type]
                created_at=m.created_at,
                todo_id=m.todo_id,
                data=dict(m.data or {}),
            )
            for m in result.scalars()
        ]

    async def find_model(self, user_id: str) -> tuple[BehaviorModel, datetime, str] | None:
        m = await self._session.get(AiUserModelModel, user_id, populate_existing=True)
        if m is None:
            return None
        return BehaviorModel.from_json(dict(m.model)), m.computed_at, m.signature

    async def save_model(
        self,
        user_id: str,
        model: BehaviorModel,
        computed_at: datetime,
        key: str,
        signature: str,
    ) -> bool:
        await self._session.execute(_LOCK_SQL, {"user_id": user_id})
        # 잠금을 잡은 뒤의 새 스냅숏(READ COMMITTED)으로 다시 본다 — 그사이 커밋된 지우기가 보인다.
        if await self.event_signature(user_id) != signature:
            return False
        stmt = insert(AiUserModelModel).values(
            user_id=user_id, model=model.to_json(), computed_at=computed_at, signature=key
        )
        await self._session.execute(
            stmt.on_conflict_do_update(
                index_elements=[AiUserModelModel.user_id],
                set_={
                    "model": stmt.excluded.model,
                    "computed_at": computed_at,
                    "signature": key,
                },
            )
        )
        return True

    async def reset(self, user_id: str) -> None:
        await self._session.execute(_LOCK_SQL, {"user_id": user_id})
        await self._session.execute(
            delete(AiBehaviorEventModel).where(AiBehaviorEventModel.user_id == user_id)
        )
        await self._session.execute(
            delete(AiUserModelModel).where(AiUserModelModel.user_id == user_id)
        )

    async def purge_before(self, before: datetime) -> int:
        result = await self._session.execute(
            delete(AiBehaviorEventModel).where(AiBehaviorEventModel.created_at < before)
        )
        # 지우면 기록 서명이 바뀌어 다음 추천 때 다시 계산된다.
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
