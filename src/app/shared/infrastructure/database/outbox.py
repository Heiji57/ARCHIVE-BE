"""outbox 공통 — DB 변경과 **같은 트랜잭션**에 바깥(Google 등)에 할 일을 적어 두는 테이블.

커밋되면 할 일이 반드시 남고, 롤백되면 함께 사라진다. beat 작업이 커밋된 행을 읽어 실행하고
성공하면 지운다(`worker/outbox.py`). 바깥 호출은 한 번 넘게 갈 수 있으니 멱등이어야 한다.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Integer, String, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column


class OutboxMixin:
    id: Mapped[str] = mapped_column(String, primary_key=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OutboxRepository[M: OutboxMixin]:
    """비우는 작업이 쓰는 부분. 적는 쪽(무엇을 할지)은 각 모듈의 리포지터리가 더한다."""

    model: type[M]

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_due(self, now: datetime, limit: int) -> list[M]:
        result = await self._session.execute(
            select(self.model)
            .where(self.model.next_attempt_at <= now)
            .order_by(self.model.next_attempt_at)
            .limit(limit)
        )
        return list(result.scalars())

    async def lock_due(self, id: str, now: datetime) -> M | None:
        """실행하는 동안 행을 잠근다. 취소됐거나 다른 작업이 잡았으면 None."""
        result = await self._session.execute(
            select(self.model)
            .where(self.model.id == id, self.model.next_attempt_at <= now)
            .with_for_update(skip_locked=True)
        )
        return result.scalar_one_or_none()

    async def remove(self, row: Any) -> None:
        await self._session.delete(row)
