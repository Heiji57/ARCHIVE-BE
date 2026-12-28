from abc import ABC, abstractmethod
from datetime import date, datetime, timedelta

from app.chat.domain.models.chat import ChatConnection, ChatDelivery, ChatProvider


class IChatRepository(ABC):
    """메신저 연결·배달 기록·알림 선점."""

    @abstractmethod
    async def find(
        self, user_id: str, provider: ChatProvider, for_update: bool = False
    ) -> ChatConnection | None: ...

    @abstractmethod
    async def find_by_id(self, connection_id: str) -> ChatConnection | None: ...

    @abstractmethod
    async def find_by_external(
        self, provider: ChatProvider, external_user_id: str
    ) -> ChatConnection | None: ...

    @abstractmethod
    async def list_active(self, provider: ChatProvider) -> list[ChatConnection]:
        """DM 을 보낼 수 있고 하나라도 켠 연결(지운 계정 제외)."""
        ...

    @abstractmethod
    async def save(self, connection: ChatConnection) -> ChatConnection:
        """다른 계정이 같은 외부 계정을 쓰면 ChatAccountAlreadyLinkedException."""
        ...

    @abstractmethod
    async def delete(self, user_id: str, provider: ChatProvider) -> None:
        """연결과 배달·선점 기록."""
        ...

    @abstractmethod
    async def delete_all_for_user(self, user_id: str) -> None: ...

    @abstractmethod
    async def delete_deliveries(self, connection_id: str) -> None: ...

    @abstractmethod
    async def set_status(self, connection_id: str, status: str) -> None: ...

    @abstractmethod
    async def set_dm_channel(self, connection_id: str, channel_id: str) -> None: ...

    @abstractmethod
    async def mark_sent(self, connection_id: str, at: datetime) -> None: ...

    # ── 선점(조건부 UPDATE·유일 키) ──
    @abstractmethod
    async def claim_retro(self, connection_id: str, day: date) -> bool:
        """그 날짜의 회고 알림 차례를 가져간다. 이미 그날(이후)을 가져갔으면 False."""
        ...

    @abstractmethod
    async def claim_free_check(self, connection_id: str, gap_start: datetime) -> bool: ...

    @abstractmethod
    async def claim_free_send(
        self, connection_id: str, day: date, now: datetime, per_day: int, spacing: timedelta
    ) -> bool: ...

    @abstractmethod
    async def claim_reminder(self, connection_id: str, todo_key: str, start_at: datetime) -> bool:
        """(연결, 할 일, 시작 시각)마다 한 번. 이미 있으면 False."""
        ...

    # ── 배달 ──
    @abstractmethod
    async def add_delivery(self, delivery: ChatDelivery) -> None: ...

    @abstractmethod
    async def find_delivery(
        self, delivery_id: str, for_update: bool = False
    ) -> ChatDelivery | None: ...

    @abstractmethod
    async def save_delivery(self, delivery: ChatDelivery) -> None: ...

    @abstractmethod
    async def set_message_id(self, delivery_id: str, message_id: str, now: datetime) -> None:
        """보낸 뒤 메시지 id 만 남긴다 — 그사이 버튼이 바꾼 내용·상태는 그대로."""
        ...

    @abstractmethod
    async def open_pending(self, delivery_id: str) -> bool:
        """pending → open. 한 곳만 성공한다(회고 작업과 뒤처리 중 먼저 온 쪽이 보낸다)."""
        ...

    @abstractmethod
    async def list_stale_pending(self, before: datetime) -> list[ChatDelivery]: ...

    @abstractmethod
    async def purge(self, deliveries_before: datetime, claims_before: datetime) -> None: ...
