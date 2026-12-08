"""AI 사용량 상한 — 요청 수는 POST 때 원자적으로 센다(실제 DB).

- 상한 1 남은 상태에서 동시에 N 번 보내면 정확히 1 번만 받는다(나머지 429).
- 거절된 요청은 센 1 을 되돌린다 — 트랜잭션이 커밋되든 롤백되든 사용량이 부풀지 않는다.
- 차례가 실패해도 POST 때 센 요청 수는 남고, 쓴 토큰은 `TokenMeter` 로 따로 기록된다.
"""

import asyncio
import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.application.services.agent import AgentContext, TokenMeter, run_turn
from app.ai.application.use_cases.conversations import ConversationsUseCase, PostMessageUseCase
from app.ai.application.use_cases.usage import AiUsageService
from app.ai.domain.exceptions.exceptions import AiUsageLimitExceededException
from app.ai.domain.models.agent import ModelTurn, ToolCall
from app.ai.infrastructure.persistence.repositories.conversation_repo import ConversationRepository
from app.ai.infrastructure.persistence.repositories.suggestion_repo import AiUsageRepository
from app.settings.domain.models.user_settings import UserSettings
from app.shared.domain.exceptions.external import AIServiceException
from app.user.infrastructure.persistence.repositories.user_repo import UserRepository

# 기본값 없음 — 실수로 개발/운영 DB 에 붙지 않게 TEST_DATABASE_URL 이 없으면 건너뛴다.
_TEST_DB_URL = os.environ.get("TEST_DATABASE_URL")
_USER = "usr_ai_usage_reserve"
_DAY_LIMIT = 3


@pytest.fixture
async def factory():
    if not _TEST_DB_URL:
        pytest.skip("TEST_DATABASE_URL 이 없다")
    engine = create_async_engine(_TEST_DB_URL)
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            if await s.scalar(text("SELECT to_regclass('public.ai_usage')")) is None:
                pytest.skip("TEST_DATABASE_URL 의 DB 가 최신 마이그레이션이 아니다")
    except OSError:
        pytest.skip("test DB unavailable")
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
        await s.execute(
            text(
                "INSERT INTO users (id, email, created_at, country, timezone)"
                " VALUES (:id, 'reserve@example.invalid', now(), 'KR', 'Asia/Seoul')"
            ),
            {"id": _USER},
        )
    yield f
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
    await engine.dispose()


def _usage(s) -> AiUsageService:
    return AiUsageService(AiUsageRepository(s), UserRepository(s), _DAY_LIMIT, 1000)


def _today() -> str:
    return datetime.now(UTC).astimezone(ZoneInfo("Asia/Seoul")).date().isoformat()


async def _seed_used(f, requests: int) -> None:
    async with f.begin() as s:
        await s.execute(
            text(
                "INSERT INTO ai_usage (user_id, date_key, requests, input_tokens, output_tokens)"
                " VALUES (:u, :d, :r, 0, 0)"
            ),
            {"u": _USER, "d": _today(), "r": requests},
        )


async def _new_conversation(f) -> str:
    async with f.begin() as s:
        return (await ConversationsUseCase(ConversationRepository(s)).create(_USER)).id


async def _post(f, conversation_id: str, n: int) -> bool:
    """요청 하나 = 트랜잭션 하나. 받으면 True, 429 면 False."""
    try:
        async with f.begin() as s:
            await PostMessageUseCase(ConversationRepository(s), _usage(s)).execute(
                _USER, conversation_id, f"hello {n}", None
            )
            # 다른 요청이 같은 사용량을 읽을 틈을 넓힌다 — 예전 check→record 방식이면 여기서 샌다.
            await asyncio.sleep(0.05)
        return True
    except AiUsageLimitExceededException as e:
        assert e.details == [{"scope": "day", "used": _DAY_LIMIT, "limit": _DAY_LIMIT}]
        return False


async def _row(f) -> tuple[int, int, int]:
    async with f.begin() as s:
        r = (
            await s.execute(
                text(
                    "SELECT requests, input_tokens, output_tokens FROM ai_usage"
                    " WHERE user_id = :u AND date_key = :d"
                ),
                {"u": _USER, "d": _today()},
            )
        ).one()
    return r[0], r[1], r[2]


async def test_concurrent_posts_at_limit_minus_one_accept_exactly_one(factory):
    await _seed_used(factory, _DAY_LIMIT - 1)
    conversation_id = await _new_conversation(factory)
    results = await asyncio.gather(*(_post(factory, conversation_id, n) for n in range(6)))
    assert sum(results) == 1
    assert (await _row(factory))[0] == _DAY_LIMIT
    async with factory.begin() as s:
        msgs = await ConversationsUseCase(ConversationRepository(s)).messages(
            _USER, conversation_id
        )
    assert len(msgs) == 1


async def test_rejected_post_does_not_inflate_usage_even_if_committed(factory):
    """거절 경로가 예외를 삼키고 커밋돼도(예약 dispatcher 처럼) 센 1 은 되돌려져 있다."""
    await _seed_used(factory, _DAY_LIMIT)
    async with factory.begin() as s:
        with pytest.raises(AiUsageLimitExceededException):
            await _usage(s).reserve(_USER)
    assert (await _row(factory))[0] == _DAY_LIMIT


async def test_failed_turn_keeps_request_and_records_spent_tokens(factory):
    class _FailsOnSecondCall:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, system, history, tools):
            self.calls += 1
            if self.calls == 1:
                return ModelTurn(
                    text=None,
                    calls=(ToolCall("unknown_tool", {}),),
                    input_tokens=11,
                    output_tokens=7,
                )
            raise AIServiceException("boom")

    conversation_id = await _new_conversation(factory)
    assert await _post(factory, conversation_id, 0)

    class _Sink:
        async def emit(self, event):
            pass

    meter = TokenMeter()
    with pytest.raises(AIServiceException):
        async with factory.begin() as s:  # 차례 트랜잭션 — 예외로 롤백된다
            ctx = AgentContext(
                user_id=_USER,
                conversation_id=conversation_id,
                settings=UserSettings.default(_USER),
                tz=ZoneInfo("Asia/Seoul"),
                now=datetime.now(UTC),
                todos=None,  # type: ignore[arg-type]
                commits=None,  # type: ignore[arg-type]
                retros=None,  # type: ignore[arg-type]
                proposals=None,  # type: ignore[arg-type]
                sink=_Sink(),
                meter=meter,
            )
            await run_turn(ctx, [], _FailsOnSecondCall())  # type: ignore[arg-type]
    assert (meter.input_tokens, meter.output_tokens) == (11, 7)
    # 워커 `_fail` 이 하는 일 — 새 트랜잭션에 토큰만 더한다.
    async with factory.begin() as s:
        await _usage(s).record(_USER, meter.input_tokens, meter.output_tokens)
    assert await _row(factory) == (1, 11, 7)
