"""chat 포트의 나머지 구현 — 회고 존재 확인, 변경 이벤트, 트랜잭션, state·횟수 제한, 작업 예약."""

import json
import secrets
from contextlib import AbstractAsyncContextManager

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.application.dtos.message import Changed
from app.notification.application.services.notifier import STREAM_CHANNEL
from app.retrospective.domain.repositories.repository import IJournalEntryRepository

_log = structlog.get_logger(__name__)

STATE_TTL_SECONDS = 600
SEND_NOW_COOLDOWN_SECONDS = 60
SEND_NOW_PER_DAY = 5


class ChatRetroAdapter:
    def __init__(self, entries: IJournalEntryRepository) -> None:
        self._entries = entries

    async def exists(self, user_id: str, date_key: str) -> bool:
        return await self._entries.find_by_date_key(user_id, date_key, "daily") is not None


class RedisChangePublisher:
    """알림 SSE 채널로 '다시 읽어라' 만 보낸다(`id` 없음 — 알림이 아니다)."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def changed(self, user_id: str, change: Changed) -> None:
        try:
            await self._redis.publish(
                STREAM_CHANNEL.format(user_id=user_id),
                json.dumps(
                    {
                        "resource": "changed",
                        "dateKeys": change.date_keys,
                        "todoIds": change.todo_ids,
                        "entryIds": change.entry_ids,
                    }
                ),
            )
        except RedisError:
            # 화면 갱신 알림 실패가 이미 커밋한 처리를 실패로 보이게 하지 않는다.
            _log.warning("chat.publish_failed", exc_info=True)


class SessionTransaction:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        await self._session.commit()

    def savepoint(self) -> AbstractAsyncContextManager[object]:
        return self._session.begin_nested()


class RedisOAuthStateStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @staticmethod
    def _key(state: str) -> str:
        return f"chat:oauth:state:{state}"

    async def create(self, user_id: str, provider: str) -> str:
        state = secrets.token_urlsafe(32)
        await self._redis.setex(
            self._key(state),
            STATE_TTL_SECONDS,
            json.dumps({"user_id": user_id, "provider": provider}),
        )
        return state

    async def consume(self, state: str, provider: str) -> str | None:
        raw = await self._redis.getdel(self._key(state))
        if raw is None:
            return None
        data = json.loads(raw)
        return str(data["user_id"]) if data["provider"] == provider else None


class RedisSendNowLimiter:
    """1분에 한 번, 하루(24시간) 다섯 번."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def allow(self, user_id: str) -> bool:
        cooldown = f"chat:sendnow:cooldown:{user_id}"
        if not await self._redis.set(cooldown, "1", nx=True, ex=SEND_NOW_COOLDOWN_SECONDS):
            return False
        daily = f"chat:sendnow:daily:{user_id}"
        count = await self._redis.incr(daily)
        if count == 1:
            await self._redis.expire(daily, 86_400)
        return int(count) <= SEND_NOW_PER_DAY


class CeleryRetroJobQueue:
    def enqueue(self, delivery_id: str) -> None:
        from app.worker.celery_app import celery_app  # API 가 Celery 를 처음 쓸 때 만든다

        celery_app.send_task("worker.deliver_chat_retro", args=[delivery_id], queue="ai_tasks")
