from collections.abc import AsyncIterable

from dishka import Provider, Scope, provide
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.application.ports import (
    ChangePublisher,
    ChatRetroPort,
    ChatTodoPort,
    MessengerPort,
    OAuthStateStore,
    ProposalPort,
    RetroJobQueue,
    SendNowLimiter,
    SuggestionPort,
    Transaction,
)
from app.chat.application.use_cases.connections import ChatConnectionsUseCase
from app.chat.application.use_cases.context import UserViews
from app.chat.application.use_cases.interactions import ChatInteractionUseCase
from app.chat.application.use_cases.retro import RetroMessageUseCase
from app.chat.application.use_cases.sender import ChatSender
from app.chat.application.use_cases.tick import ChatTickUseCase
from app.chat.domain.repositories.repository import IChatRepository
from app.chat.infrastructure.adapters.platform import (
    CeleryRetroJobQueue,
    ChatRetroAdapter,
    RedisChangePublisher,
    RedisOAuthStateStore,
    RedisSendNowLimiter,
    SessionTransaction,
)
from app.chat.infrastructure.adapters.proposal_adapter import ChatProposalAdapter
from app.chat.infrastructure.adapters.suggestion_adapter import ChatSuggestionAdapter
from app.chat.infrastructure.adapters.todo_adapter import ChatTodoAdapter
from app.chat.infrastructure.discord.client import DiscordClient
from app.chat.infrastructure.persistence.repositories.chat_repo import ChatRepository
from app.shared.infrastructure.config.settings import AppConfig


class ChatProvider(Provider):
    """chat 모듈 — 메신저 알림. provider 를 바꾸려면 `messenger` 만 갈아 끼운다."""

    scope = Scope.REQUEST

    @provide(scope=Scope.APP)
    async def messenger(self, config: AppConfig) -> AsyncIterable[MessengerPort]:
        client = DiscordClient(config.discord)
        yield client
        await client.close()

    @provide(scope=Scope.APP)
    def publisher(self, config: AppConfig) -> ChangePublisher:
        return RedisChangePublisher(
            Redis.from_url(config.redis.cache_url, decode_responses=True)
        )

    @provide(scope=Scope.APP)
    def state_store(self, config: AppConfig) -> OAuthStateStore:
        return RedisOAuthStateStore(
            Redis.from_url(config.redis.cache_url, decode_responses=True)
        )

    @provide(scope=Scope.APP)
    def send_now_limiter(self, config: AppConfig) -> SendNowLimiter:
        return RedisSendNowLimiter(Redis.from_url(config.redis.cache_url, decode_responses=True))

    @provide(scope=Scope.APP)
    def retro_jobs(self) -> RetroJobQueue:
        return CeleryRetroJobQueue()

    @provide
    def chat_repo(self, session: AsyncSession) -> IChatRepository:
        return ChatRepository(session)

    @provide
    def transaction(self, session: AsyncSession) -> Transaction:
        return SessionTransaction(session)

    todo_port = provide(ChatTodoAdapter, provides=ChatTodoPort)
    suggestion_port = provide(ChatSuggestionAdapter, provides=SuggestionPort)
    proposal_port = provide(ChatProposalAdapter, provides=ProposalPort)
    retro_port = provide(ChatRetroAdapter, provides=ChatRetroPort)

    views = provide(UserViews)
    sender = provide(ChatSender)
    connections = provide(ChatConnectionsUseCase)
    tick = provide(ChatTickUseCase)
    interactions = provide(ChatInteractionUseCase)

    @provide
    def retro_message(
        self,
        config: AppConfig,
        repo: IChatRepository,
        proposals: ProposalPort,
        todos: ChatTodoPort,
        retros: ChatRetroPort,
        messenger: MessengerPort,
        sender: ChatSender,
        views: UserViews,
        tx: Transaction,
    ) -> RetroMessageUseCase:
        return RetroMessageUseCase(
            repo,
            proposals,
            todos,
            retros,
            messenger,
            sender,
            views,
            tx,
            config.frontend_url.rstrip("/"),
        )
