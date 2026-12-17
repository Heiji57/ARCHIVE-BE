"""`CalendarSyncScheduler` 구현 — `worker.sync_user_calendar` 를 calendar 큐에 넣는다.

- 중복 방지: Redis `SET NX EX` 락(`calsync:requested:{user_id}`). 락 TTL 안에는 한 번만 넣는다 —
  첫 화면이 기간 조회를 여러 개 동시에 보내도 동기화는 하나. 락 저장소 장애면 락 없이 넣는다.
- 요청은 태스크 넣기를 기다리지 않는다: `apply_async` 는 브로커로 가는 동기 호출이라 executor
  스레드로 넘기고, 실패는 그 스레드에서 기록만 한다(락은 TTL 로 풀린다 — 그 뒤 요청이 다시 맡긴다).
"""

import asyncio

import structlog
from kombu.exceptions import OperationalError as BrokerError
from redis.asyncio import Redis
from redis.exceptions import RedisError

_log = structlog.get_logger(__name__)
_LOCK_KEY = "calsync:requested:{user_id}"


def _enqueue(user_id: str) -> None:
    from app.worker.tasks.sync_calendars import sync_user_calendar_task

    try:
        sync_user_calendar_task.apply_async(args=[user_id], queue="calendar")
    except BrokerError:
        _log.warning("calendar.sync_request.enqueue_failed", user_id=user_id, exc_info=True)
    except Exception:
        # 아무도 기다리지 않는 스레드의 최상위 — 여기서 안 남기면 버려진 future 에 묻힌다.
        _log.error("calendar.sync_request.enqueue_crashed", user_id=user_id, exc_info=True)


class CeleryCalendarSyncScheduler:
    def __init__(self, redis: Redis, lock_seconds: int) -> None:
        self._redis = redis
        self._lock_seconds = max(lock_seconds, 1)

    async def request_sync(self, user_id: str) -> None:
        try:
            acquired = await self._redis.set(
                _LOCK_KEY.format(user_id=user_id), "1", nx=True, ex=self._lock_seconds
            )
        except RedisError:
            _log.warning("calendar.sync_request.lock_failed", user_id=user_id, exc_info=True)
            acquired = True
        if not acquired:
            return
        asyncio.get_running_loop().run_in_executor(None, _enqueue, user_id)
