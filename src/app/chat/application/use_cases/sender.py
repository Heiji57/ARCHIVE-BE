"""배달 한 건 보내기 — 막힘이면 연결을 blocked 로, 성공이면 메시지 id 를 남긴다."""

from datetime import UTC, datetime
from typing import Literal

import structlog

from app.chat.application.dtos.message import OutMessage
from app.chat.application.ports import MessengerPort, MessengerSendError, Transaction
from app.chat.domain.exceptions.exceptions import ChatDeliveryBlockedException
from app.chat.domain.models.chat import ChatConnection, ChatDelivery
from app.chat.domain.repositories.repository import IChatRepository

_log = structlog.get_logger(__name__)

SendResult = Literal["sent", "blocked", "failed"]


class ChatSender:
    def __init__(self, repo: IChatRepository, messenger: MessengerPort, tx: Transaction) -> None:
        self._repo = repo
        self._messenger = messenger
        self._tx = tx

    async def send(
        self, connection: ChatConnection, delivery: ChatDelivery, message: OutMessage
    ) -> SendResult:
        """호출 전에 선점과 배달 행을 커밋해 둔다(at-most-once). 실패해도 다시 보내지 않는다."""
        try:
            channel = connection.dm_channel_id
            if channel is None:
                channel = await self._messenger.open_dm(connection.external_user_id)
                await self._repo.set_dm_channel(connection.id, channel)
            message_id = await self._messenger.send(channel, message)
        except ChatDeliveryBlockedException:
            await self._repo.set_status(connection.id, "blocked")
            await self._tx.commit()
            return "blocked"
        except MessengerSendError:
            _log.warning("chat.send_failed", user_id=connection.user_id, exc_info=True)
            await self._tx.commit()
            return "failed"
        now = datetime.now(UTC)
        # 보내는 사이에 버튼이 눌렸을 수 있다 — 배달 전체를 다시 쓰지 않고 메시지 id 만 남긴다.
        await self._repo.set_message_id(delivery.id, message_id, now)
        await self._repo.mark_sent(connection.id, now)
        await self._tx.commit()
        return "sent"
