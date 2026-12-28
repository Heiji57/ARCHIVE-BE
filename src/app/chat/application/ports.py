"""chat 응용 계층이 쓰는 좁은 포트. 메신저(provider) 경계는 `MessengerPort` 하나다."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from app.chat.application.dtos.message import Changed, Identity, OutMessage
from app.chat.domain.models.chat import ChatProvider


class MessengerPort(Protocol):
    provider: ChatProvider

    @property
    def available(self) -> bool: ...

    def escape(self, text: str) -> str:
        """남이 쓸 수 있는 글을 서식·링크·멘션이 되지 않게."""
        ...

    def authorize_url(self, state: str) -> str: ...

    async def identify(self, code: str) -> Identity:
        """OAuth code → 누구인지. 토큰은 저장하지 않는다. 실패하면 ChatOAuthFailedException."""
        ...

    async def open_dm(self, external_user_id: str) -> str: ...

    async def send(self, channel_id: str, message: OutMessage) -> str:
        """보낸 메시지 id. 상대가 받을 수 없으면 ChatDeliveryBlockedException."""
        ...

    async def edit(self, channel_id: str, message_id: str, message: OutMessage) -> None: ...


class MessengerSendError(Exception):
    """보내기 실패(네트워크·429·5xx) — 상대가 막은 것이 아니다. 다시 보내지 않는다."""


@dataclass(frozen=True)
class ChatTodo:
    id: str
    key: str  # 알림 한 번의 단위 — 반복이면 "series:원래 날짜", 아니면 id
    title: str
    date_key: str
    status: str
    start: datetime | None
    end: datetime | None


class ChatTodoPort(Protocol):
    async def list_between(self, user_id: str, from_day: date, to_day: date) -> list[ChatTodo]:
        """반복 회차를 펼친 할 일."""
        ...

    async def get(self, user_id: str, todo_id: str) -> ChatTodo | None: ...

    async def set_status(self, user_id: str, todo_id: str, status: str) -> str:
        """바뀐 할 일 id(가상 회차면 새 row id)."""
        ...

    async def create(self, user_id: str, title: str, date_key: str) -> str: ...

    async def delete(self, user_id: str, todo_id: str) -> None: ...


class SlotUnavailableError(Exception):
    """추천한 칸을 다시 잡을 수 없다 — reason 은 문구 키(slot_taken | slot_over)."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class ChatSuggestion:
    id: str
    kind: str  # free_slot | overdue
    todo_id: str
    title: str
    slot: tuple[datetime, datetime] | None


@dataclass(frozen=True)
class AppliedSuggestion:
    todo_id: str
    date_keys: list[str]
    slot: tuple[datetime, datetime] | None


class SuggestionPort(Protocol):
    async def pick(
        self,
        user_id: str,
        day: date,
        now: datetime,
        until: datetime,
        exclude_todo_ids: set[str],
    ) -> ChatSuggestion | None:
        """보여 줄 추천 하나(빈 칸, 없으면 지난 마감). 그것만 저장·기록된다.
        빈 칸 추천은 지금 비어 있는 구간(`until` 까지) 안에 들어가는 것만."""
        ...

    async def apply(self, user_id: str, suggestion_id: str, now: datetime) -> AppliedSuggestion:
        """빈 칸이 지났으면 같은 길이로 지금부터 다시 잡는다. 겹치거나 일하는 시간을 넘으면 거절."""
        ...

    async def dismiss(self, user_id: str, suggestion_id: str) -> None: ...

    async def undo(self, user_id: str, suggestion_id: str) -> AppliedSuggestion: ...


@dataclass(frozen=True)
class ChatProposal:
    id: str
    kind: str  # add | move | retro_draft
    status: str
    items: list[dict[str, Any]]
    provenance: dict[str, Any] | None
    applied: dict[str, Any] | None
    undoable: bool


class ProposalPort(Protocol):
    async def list_for_conversation(self, conversation_id: str) -> list[ChatProposal]: ...

    async def get(self, user_id: str, proposal_id: str) -> ChatProposal | None: ...

    async def apply(self, user_id: str, proposal_id: str, item_keys: list[str]) -> ChatProposal:
        """사용자가 메시지에서 내용을 보고 승인한 적용."""
        ...

    async def undo(self, user_id: str, proposal_id: str) -> list[str]:
        """건너뛴 항목 key."""
        ...

    async def dismiss(self, user_id: str, proposal_id: str) -> None: ...


class ChatRetroPort(Protocol):
    async def exists(self, user_id: str, date_key: str) -> bool:
        """그날의 일간 회고가 있는지."""
        ...


class ChangePublisher(Protocol):
    async def changed(self, user_id: str, change: Changed) -> None: ...


class Transaction(Protocol):
    async def commit(self) -> None: ...

    def savepoint(self) -> AbstractAsyncContextManager[object]: ...


class OAuthStateStore(Protocol):
    async def create(self, user_id: str, provider: str) -> str: ...

    async def consume(self, state: str, provider: str) -> str | None:
        """한 번만. 없거나 다른 provider 면 None."""
        ...


class SendNowLimiter(Protocol):
    async def allow(self, user_id: str) -> bool: ...


class RetroJobQueue(Protocol):
    def enqueue(self, delivery_id: str) -> None: ...
