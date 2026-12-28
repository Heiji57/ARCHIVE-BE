"""메신저 연결과 배달 기록. provider 는 `discord | slack`(이번에는 discord 만 동작)."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from app.shared.domain.models.base import BaseEntity

ChatProvider = Literal["discord", "slack"]
PROVIDERS: tuple[ChatProvider, ...] = ("discord", "slack")
ConnectionStatus = Literal["ok", "blocked"]  # blocked = 연결했지만 DM 을 보낼 수 없음
DeliveryKind = Literal["schedule", "free_slot", "retro"]
# pending = 선점만 하고 아직 안 보냄(회고) | open = 버튼을 누를 수 있음
DeliveryState = Literal["pending", "open", "done"]

LEAD_MINUTES = (0, 5, 10, 30)
DEFAULT_RETRO_AT = "21:30"


@dataclass(kw_only=True)
class ChatConnection(BaseEntity):
    user_id: str
    provider: ChatProvider
    external_user_id: str
    account_name: str | None = None
    dm_channel_id: str | None = None
    status: ConnectionStatus = "ok"
    schedule_enabled: bool = True
    lead_minutes: int = 10
    free_slot_enabled: bool = True
    retro_enabled: bool = True
    retro_at: str = DEFAULT_RETRO_AT
    retro_sent_date: date | None = None  # 회고 알림을 선점한 대상 날짜
    free_day: date | None = None
    free_count: int = 0
    free_sent_at: datetime | None = None
    free_checked_at: datetime | None = None  # 마지막으로 추천을 찾아본 빈 구간의 시작
    last_sent_at: datetime | None = None


@dataclass(kw_only=True)
class ChatDelivery(BaseEntity):
    connection_id: str
    user_id: str
    kind: DeliveryKind
    state: DeliveryState = "open"
    message_id: str | None = None  # 메신저 쪽 메시지 id
    payload: dict[str, Any] = field(default_factory=dict)
    handled_interaction_ids: list[str] = field(default_factory=list)
