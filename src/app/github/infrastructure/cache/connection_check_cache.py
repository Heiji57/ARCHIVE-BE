"""GitHub 토큰 검증 결과 캐시 (Redis).

키 `gh:conn:{user_id}:{sha256(access_token)[:16]}`, 값은 GitHub login.
토큰 원문은 저장하지 않는다. Redis 장애·깨진 값은 미스/무시로 흡수한다 — 검증은 GitHub 로 계속된다.
"""

import hashlib

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.github.domain.repositories.repository import IConnectionCheckCache

_log = structlog.get_logger(__name__)
_PREFIX = "gh:conn"


def _key(user_id: str, access_token: str) -> str:
    digest = hashlib.sha256(access_token.encode()).hexdigest()[:16]
    return f"{_PREFIX}:{user_id}:{digest}"


class RedisConnectionCheckCache(IConnectionCheckCache):
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def get_login(self, user_id: str, access_token: str) -> str | None:
        try:
            raw = await self._redis.get(_key(user_id, access_token))
        except RedisError:
            _log.warning("github.connection_cache.get_failed", user_id=user_id, exc_info=True)
            return None
        return raw if isinstance(raw, str) and raw else None

    async def set_login(
        self, user_id: str, access_token: str, login: str, ttl_seconds: int
    ) -> None:
        try:
            await self._redis.setex(_key(user_id, access_token), ttl_seconds, login)
        except RedisError:
            _log.warning("github.connection_cache.set_failed", user_id=user_id, exc_info=True)
