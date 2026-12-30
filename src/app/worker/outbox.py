"""outbox 한 줄 실행 — 성공하면 지우고, 실패하면 간격을 늘려 다시, 24시간이 지나면 포기한다."""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.shared.infrastructure.database.outbox import OutboxMixin, OutboxRepository

_log = structlog.get_logger(__name__)

BATCH = 500
GIVE_UP_AFTER = timedelta(hours=24)
_FIRST_DELAY = timedelta(minutes=1)
_MAX_DELAY = timedelta(hours=1)


def retry_delay(attempts: int) -> timedelta:
    """1분 → 2분 → 4분 … 최대 1시간."""
    return min(_FIRST_DELAY * (1 << min(attempts - 1, 10)), _MAX_DELAY)


async def run_one[M: OutboxMixin](
    factory: async_sessionmaker[AsyncSession],
    repo_type: type[OutboxRepository[M]],
    row_id: str,
    now: datetime,
    send: Callable[[M], Awaitable[bool]],
) -> None:
    """`send` 가 True 면 끝난 것. 바깥 호출 동안 행을 잠가 둔다 — 그 사이 할 일을 취소하려는
    쪽(휴지통 되살리기)이 결과를 기다렸다가 '이미 했다/아직이다'를 정확히 알게."""
    async with factory.begin() as session:
        repo = repo_type(session)
        row = await repo.lock_due(row_id, now)
        if row is None:
            return
        try:
            done = await send(row)
        except Exception:
            # 배치 항목 격리 경계 — 한 줄의 버그가 나머지를 막거나 매분 되풀이되지 않게.
            _log.exception("outbox.unexpected", outbox=repo.model.__name__, id=row.id)
            done = False
        if done:
            await repo.remove(row)
            return
        row.attempts += 1
        if now - row.created_at >= GIVE_UP_AFTER:
            _log.error(
                "outbox.gave_up", outbox=repo.model.__name__, id=row.id, attempts=row.attempts
            )
            await repo.remove(row)
            return
        row.next_attempt_at = now + retry_delay(row.attempts)
