"""`GET /github/connection` 토큰 검증 캐시.

대상: `GetConnectionStatusUseCase` + `RedisConnectionCheckCache`.

- 캐시에 login 이 있으면 GitHub 를 부르지 않고 connected=true.
- 캐시가 없으면 GitHub `GET /user` 로 검증하고, 성공한 결과만 TTL 과 함께 저장한다.
- 토큰 거절·GitHub 장애는 저장하지 않는다(다음 요청이 다시 확인).
- 키는 사용자 + 토큰 해시 — 재연결로 토큰이 바뀌면 이전 캐시를 쓰지 않는다. 토큰 원문은 키에 없다.
- Redis 장애는 미스/무시로 흡수한다.
"""

from types import SimpleNamespace

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.auth.domain.models.value_objects import OAuthProvider
from app.github.application.use_cases.get_connection_status import (
    VERIFY_CACHE_TTL_SECONDS,
    GetConnectionStatusUseCase,
)
from app.github.domain.exceptions.exceptions import (
    GitHubApiUnavailableException,
    GitHubTokenInvalidException,
)
from app.github.infrastructure.cache.connection_check_cache import RedisConnectionCheckCache


class _Settings:
    async def find_by_user_id(self, user_id):
        return SimpleNamespace(github_push_target_repository_id="ghr_1")


class _OAuth:
    def __init__(self, token: str = "tok") -> None:
        self.token = token

    async def find_by_user_id(self, user_id):
        return [
            SimpleNamespace(
                provider=OAuthProvider.GITHUB,
                access_token=self.token,
                provider_verified_emails=["a@b.com"],
            )
        ]


class _Api:
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.calls = 0
        self.result = result
        self.error = error

    async def get_authenticated_user(self, token):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return SimpleNamespace(login=self.result)


class _FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.fail = fail

    async def get(self, key):
        if self.fail:
            raise RedisConnectionError("down")
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        if self.fail:
            raise RedisConnectionError("down")
        self.store[key] = value
        self.ttl[key] = ttl


def _use_case(api, redis, token="tok"):
    cache = RedisConnectionCheckCache(redis)  # type: ignore[arg-type]
    return GetConnectionStatusUseCase(_OAuth(token), _Settings(), api, cache)  # type: ignore[arg-type]


async def test_second_call_is_served_from_cache_without_github():
    api, redis = _Api(result="octo"), _FakeRedis()

    first = await _use_case(api, redis).execute("usr_1")
    second = await _use_case(api, redis).execute("usr_1")

    assert api.calls == 1
    for status in (first, second):
        assert status.connected is True
        assert status.login == "octo"
        assert status.push_target_repository_id == "ghr_1"
        assert status.has_verified_emails is True
    assert list(redis.ttl.values()) == [VERIFY_CACHE_TTL_SECONDS]


def test_key_holds_token_hash_not_token():
    from app.github.infrastructure.cache.connection_check_cache import _key

    key = _key("usr_1", "gho_secret_token")
    assert key.startswith("gh:conn:usr_1:")
    assert "gho_secret_token" not in key


async def test_new_token_after_reconnect_is_verified_again():
    api, redis = _Api(result="octo"), _FakeRedis()

    await _use_case(api, redis, token="old").execute("usr_1")
    await _use_case(api, redis, token="new").execute("usr_1")

    assert api.calls == 2


@pytest.mark.parametrize(
    "error", [GitHubTokenInvalidException(), GitHubApiUnavailableException()]
)
async def test_failures_are_not_cached(error):
    api, redis = _Api(error=error), _FakeRedis()

    first = await _use_case(api, redis).execute("usr_1")
    second = await _use_case(api, redis).execute("usr_1")

    assert first.connected is False and second.connected is False
    assert api.calls == 2
    assert redis.store == {}


async def test_redis_failure_falls_back_to_github():
    api = _Api(result="octo")

    status = await _use_case(api, _FakeRedis(fail=True)).execute("usr_1")

    assert status.connected is True
    assert status.login == "octo"
    assert api.calls == 1
