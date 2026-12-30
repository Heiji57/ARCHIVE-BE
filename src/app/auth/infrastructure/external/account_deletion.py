"""계정 삭제의 바깥 부분 — 남은 access token 표식(Redis), 마무리 작업 넘기기."""

from redis.asyncio import Redis

from app.auth.application.ports import DeletedAccount
from app.shared.infrastructure.auth.jwt import DELETED_USER_KEY


class RedisDeletedAccountMarker:
    def __init__(self, redis: Redis, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def mark(self, user_id: str) -> None:
        await self._redis.set(DELETED_USER_KEY.format(user_id=user_id), "1", ex=self._ttl)


class CeleryAccountDeletionDispatcher:
    async def dispatch(self, deleted: DeletedAccount) -> None:
        from app.worker.tasks.account_cleanup import finish_account_deletion_task

        finish_account_deletion_task.apply_async(
            args=[deleted.user_id, deleted.avatar_key], queue="default"
        )
