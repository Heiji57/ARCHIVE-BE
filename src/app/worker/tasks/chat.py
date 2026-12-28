"""메신저 알림 작업.

- `worker.dispatch_chat_ticks`(1분, default): 연결마다 일정 알림·빈 시간 추천·회고 시각을 본다.
  연결마다 요청 스코프 하나 — 한 사용자의 실패·지연이 다른 사용자를 막지 않는다. 작업이 죽어
  pending 으로 남은 회고 알림은 짧은 메시지로 보낸다.
- `worker.deliver_chat_retro`(ai_tasks): 고정 프롬프트로 AI 한 차례를 돌리고 결과를 보낸다.
  AI 가 실패하거나 사용량을 넘었으면 짧은 메시지.
- `worker.purge_chat_records`(하루): 오래된 배달·알림 선점 기록 삭제.

보내기는 선점을 커밋한 **뒤** 한다 — 작업이 다시 돌아도 같은 알림이 두 번 가지 않는다.
"""

import asyncio
from datetime import UTC, date, datetime, time, timedelta

import structlog
from dishka import AsyncContainer
from redis.asyncio import Redis

from app.ai.application.services.agent import TokenMeter
from app.ai.application.use_cases.ai_settings import AiSettingsUseCase
from app.ai.application.use_cases.conversations import (
    ConversationsUseCase,
    PostMessageUseCase,
    RunAiTurnUseCase,
)
from app.ai.infrastructure.events import CommitAwareSink, RedisEventSink
from app.chat.application.ports import MessengerPort
from app.chat.application.use_cases.context import UserViews
from app.chat.application.use_cases.retro import (
    RETRO_TOOLS,
    STALE_AFTER,
    RetroMessageUseCase,
    prompt,
)
from app.chat.application.use_cases.tick import ChatTickUseCase
from app.chat.domain.repositories.repository import IChatRepository
from app.shared.domain.exceptions.base import BaseAppException
from app.shared.domain.exceptions.external import AIServiceException
from app.shared.infrastructure.config.settings import get_settings
from app.worker.celery_app import celery_app
from app.worker.tasks.run_ai_turn import _fail, _get_container

_log = structlog.get_logger(__name__)

_TICK_CONCURRENCY = 10
_DELIVERY_RETENTION = timedelta(days=30)
_CLAIM_RETENTION = timedelta(days=2)


async def run_ticks(container: AsyncContainer, now: datetime) -> None:
    async with container() as request:
        if not (await request.get(MessengerPort)).available:
            return
        repo = await request.get(IChatRepository)
        connection_ids = [c.id for c in await repo.list_active("discord")]
        stale = [d.id for d in await repo.list_stale_pending(now - STALE_AFTER)]

    semaphore = asyncio.Semaphore(_TICK_CONCURRENCY)

    async def tick(connection_id: str) -> None:
        async with semaphore:
            try:
                async with container() as request:
                    await (await request.get(ChatTickUseCase)).run(connection_id, now)
            except Exception:
                # 연결별 격리 경계
                _log.exception("chat.tick_failed", connection_id=connection_id)

    await asyncio.gather(*(tick(i) for i in connection_ids))
    for delivery_id in stale:
        try:
            async with container() as request:
                await (await request.get(RetroMessageUseCase)).deliver(delivery_id, None, now)
        except Exception:
            # 배달별 격리 경계
            _log.exception("chat.stale_delivery_failed", delivery_id=delivery_id)


async def deliver_retro(
    container: AsyncContainer, delivery_id: str, redis: Redis, now: datetime
) -> None:
    async with container() as request:
        delivery = await (await request.get(IChatRepository)).find_delivery(delivery_id)
        if delivery is None or delivery.state != "pending":
            return
        view = await (await request.get(UserViews)).of(delivery.user_id)
    user_id = delivery.user_id
    day = date.fromisoformat(delivery.payload["date"])
    conversation_id = await _run_turn(
        container, user_id, delivery_id, day, view.t["conversation"].format(date=day), redis,
        # 방해 금지로 자정을 넘겨 도는 차례도 '오늘' 은 원래 날짜다.
        now if now.astimezone(view.tz).date() == day
        else datetime.combine(day, time(23, 59), view.tz),
    )
    async with container() as request:
        await (await request.get(RetroMessageUseCase)).deliver(delivery_id, conversation_id, now)


async def _run_turn(
    container: AsyncContainer,
    user_id: str,
    delivery_id: str,
    day: date,
    title: str,
    redis: Redis,
    turn_now: datetime,
) -> str | None:
    """제안이 담긴 대화 id. 실패하면 None — 롤백돼 보낼 제안이 없다."""
    meter = TokenMeter()
    conversation_id = message_id = None
    sink: CommitAwareSink | None = None
    try:
        async with container() as request:  # 사용량 확인·차감
            conversation = await (await request.get(ConversationsUseCase)).create(user_id, title)
            message = await (await request.get(PostMessageUseCase)).execute(
                user_id, conversation.id, prompt(day), {"chatDeliveryId": delivery_id}
            )
        conversation_id, message_id = conversation.id, message.id
        sink = CommitAwareSink(RedisEventSink(redis, conversation_id, reply_to=message_id))
        async with container() as request:
            options = await (await request.get(AiSettingsUseCase)).turn_options(user_id)
            await (await request.get(RunAiTurnUseCase)).execute(
                user_id,
                conversation_id,
                sink,
                expect_message_id=message_id,
                meter=meter,
                unattended=True,
                allowed_tools=RETRO_TOOLS,
                now=turn_now,
                **options,
            )
        return conversation_id
    except AIServiceException:
        code = "AI_LLM_UNAVAILABLE"
        _log.warning("chat.retro_llm_failed", delivery_id=delivery_id, exc_info=True)
    except BaseAppException as e:
        code = e.code
        _log.info("chat.retro_skipped_ai", delivery_id=delivery_id, code=code)
    except Exception:
        # 태스크 최상위 경계 — 무엇이 깨져도 짧은 알림은 가야 한다.
        code = "INTERNAL_ERROR"
        _log.exception("chat.retro_turn_failed", delivery_id=delivery_id)
    if sink is not None and conversation_id is not None:
        await _fail(sink, conversation_id, user_id, code, meter, reply_to=message_id)
    return None


@celery_app.task(name="worker.dispatch_chat_ticks")
async def dispatch_chat_ticks_task() -> None:
    await run_ticks(_get_container(), datetime.now(UTC))


@celery_app.task(name="worker.deliver_chat_retro")
async def deliver_chat_retro_task(delivery_id: str) -> None:
    redis = Redis.from_url(get_settings().redis.cache_url, decode_responses=True)
    try:
        await deliver_retro(_get_container(), delivery_id, redis, datetime.now(UTC))
    finally:
        await redis.aclose()


@celery_app.task(name="worker.purge_chat_records")
async def purge_chat_records_task() -> None:
    now = datetime.now(UTC)
    async with _get_container()() as request:
        await (await request.get(IChatRepository)).purge(
            now - _DELIVERY_RETENTION, now - _CLAIM_RETENTION
        )
