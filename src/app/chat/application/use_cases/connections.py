"""연결·해제·설정·지금 받기."""

from dataclasses import replace
from datetime import UTC, datetime

import structlog

from app.chat.application.dtos.message import OutMessage
from app.chat.application.ports import (
    MessengerPort,
    MessengerSendError,
    OAuthStateStore,
    RetroJobQueue,
    SendNowLimiter,
    Transaction,
)
from app.chat.application.use_cases.context import UserViews
from app.chat.domain.exceptions.exceptions import (
    ChatAccountAlreadyLinkedException,
    ChatDeliveryBlockedException,
    ChatNotConnectedException,
    ChatOAuthFailedException,
    ChatProviderUnavailableException,
    ChatSendRateLimitedException,
)
from app.chat.domain.models.chat import (
    PROVIDERS,
    ChatConnection,
    ChatDelivery,
    ChatProvider,
)
from app.chat.domain.repositories.repository import IChatRepository
from app.shared.domain.utils.id import generate_id

_log = structlog.get_logger(__name__)


class ChatConnectionsUseCase:
    def __init__(
        self,
        repo: IChatRepository,
        messenger: MessengerPort,
        states: OAuthStateStore,
        limiter: SendNowLimiter,
        jobs: RetroJobQueue,
        views: UserViews,
        tx: Transaction,
    ) -> None:
        self._repo = repo
        self._messenger = messenger
        self._states = states
        self._limiter = limiter
        self._jobs = jobs
        self._views = views
        self._tx = tx

    def available(self, provider: ChatProvider) -> bool:
        return provider == self._messenger.provider and self._messenger.available

    def _require_available(self, provider: ChatProvider) -> None:
        if not self.available(provider):
            raise ChatProviderUnavailableException(f"{provider} is not configured.")

    async def list_all(
        self, user_id: str
    ) -> list[tuple[ChatProvider, ChatConnection | None, bool]]:
        return [(p, await self._repo.find(user_id, p), self.available(p)) for p in PROVIDERS]

    async def connect_init(self, user_id: str, provider: ChatProvider) -> str:
        self._require_available(provider)
        state = await self._states.create(user_id, provider)
        return self._messenger.authorize_url(state)

    async def handle_callback(self, provider: ChatProvider, code: str, state: str) -> None:
        self._require_available(provider)
        user_id = await self._states.consume(state, provider)
        if user_id is None:
            raise ChatOAuthFailedException("Invalid or used state.")
        identity = await self._messenger.identify(code)

        other = await self._repo.find_by_external(provider, identity.external_user_id)
        if other is not None and other.user_id != user_id:
            raise ChatAccountAlreadyLinkedException("Linked to another account.")
        now = datetime.now(UTC)
        existing = await self._repo.find(user_id, provider, for_update=True)
        if existing is None:
            connection = ChatConnection(
                id=generate_id("chat"),
                user_id=user_id,
                provider=provider,
                external_user_id=identity.external_user_id,
                account_name=identity.account_name,
                created_at=now,
            )
        else:
            if existing.external_user_id != identity.external_user_id:
                # 다른 계정으로 바꿨다 — 옛 메시지의 버튼은 더 이상 쓸 수 없다.
                await self._repo.delete_deliveries(existing.id)
            connection = replace(
                existing,
                external_user_id=identity.external_user_id,
                account_name=identity.account_name,
                dm_channel_id=None,
                status="ok",
                updated_at=now,
            )
        connection = await self._repo.save(connection)
        await self._tx.commit()
        # 인사 메시지로 DM 이 되는지 확인한다.
        view = await self._views.of(user_id)
        try:
            await self._send_to(connection, OutMessage(view.t["greeting"]))
        except ChatDeliveryBlockedException:
            pass  # status 는 _send_to 가 남겼다 — 연결 자체는 성공
        except MessengerSendError:
            _log.warning("chat.greeting_failed", user_id=user_id, exc_info=True)
        await self._tx.commit()

    async def update(
        self,
        user_id: str,
        provider: ChatProvider,
        changes: dict[str, object],
    ) -> ChatConnection:
        """`changes` 는 보낸 필드만 — ChatConnection 필드 이름."""
        self._require_available(provider)
        connection = await self._repo.find(user_id, provider, for_update=True)
        if connection is None:
            raise ChatNotConnectedException()
        if not changes:
            return connection
        return await self._repo.save(
            replace(connection, **changes, updated_at=datetime.now(UTC))  # type: ignore[arg-type]
        )

    async def disconnect(self, user_id: str, provider: ChatProvider) -> None:
        # 설정이 빠진 뒤에도 연결을 지울 수 있어야 한다.
        if await self._repo.find(user_id, provider) is None:
            raise ChatNotConnectedException()
        await self._repo.delete(user_id, provider)

    async def send_now(self, user_id: str, provider: ChatProvider) -> None:
        """짧은 안내를 먼저 보내 DM 이 되는지 확인하고, 회고 알림 작업을 맡긴다."""
        self._require_available(provider)
        connection = await self._repo.find(user_id, provider)
        if connection is None:
            raise ChatNotConnectedException()
        if not await self._limiter.allow(user_id):
            raise ChatSendRateLimitedException("Try again later.")
        view = await self._views.of(user_id)
        try:
            await self._send_to(connection, OutMessage(view.t["preparing"]))
        except ChatDeliveryBlockedException:
            await self._tx.commit()  # 409 응답은 롤백한다 — blocked 표시는 남긴다
            raise
        except MessengerSendError:
            _log.warning("chat.send_now_probe_failed", user_id=user_id, exc_info=True)
        now = datetime.now(UTC)
        delivery = ChatDelivery(
            id=generate_id("chatd"),
            connection_id=connection.id,
            user_id=user_id,
            kind="retro",
            state="pending",
            payload={"date": now.astimezone(view.tz).date().isoformat(), "forced": True},
            created_at=now,
        )
        await self._repo.add_delivery(delivery)
        await self._tx.commit()
        self._jobs.enqueue(delivery.id)

    async def _send_to(self, connection: ChatConnection, message: OutMessage) -> None:
        try:
            channel = connection.dm_channel_id
            if channel is None:
                channel = await self._messenger.open_dm(connection.external_user_id)
                await self._repo.set_dm_channel(connection.id, channel)
            await self._messenger.send(channel, message)
        except ChatDeliveryBlockedException:
            await self._repo.set_status(connection.id, "blocked")
            raise
        await self._repo.set_status(connection.id, "ok")
