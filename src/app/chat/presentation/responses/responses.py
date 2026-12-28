from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.chat.domain.models.chat import DEFAULT_RETRO_AT, ChatConnection, ChatProvider


class ScheduleSettingsResponse(BaseModel):
    enabled: bool
    lead_minutes: int = Field(serialization_alias="leadMinutes")


class FreeSlotSettingsResponse(BaseModel):
    enabled: bool


class RetroSettingsResponse(BaseModel):
    enabled: bool
    at: str


class ChatConnectionResponse(BaseModel):
    provider: ChatProvider
    available: bool
    connected: bool
    status: str  # off | ok | blocked
    account_name: str | None = Field(serialization_alias="accountName")
    schedule: ScheduleSettingsResponse
    free_slot: FreeSlotSettingsResponse = Field(serialization_alias="freeSlot")
    retro: RetroSettingsResponse
    last_sent_at: datetime | None = Field(serialization_alias="lastSentAt")
    model_config = ConfigDict(populate_by_name=True)

    @classmethod
    def of(
        cls, provider: ChatProvider, c: ChatConnection | None, available: bool
    ) -> "ChatConnectionResponse":
        return cls(
            provider=provider,
            available=available,
            connected=c is not None,
            status=c.status if c else "off",
            account_name=c.account_name if c else None,
            schedule=ScheduleSettingsResponse(
                enabled=c.schedule_enabled if c else True,
                lead_minutes=c.lead_minutes if c else 10,
            ),
            free_slot=FreeSlotSettingsResponse(enabled=c.free_slot_enabled if c else True),
            retro=RetroSettingsResponse(
                enabled=c.retro_enabled if c else True,
                at=c.retro_at if c else DEFAULT_RETRO_AT,
            ),
            last_sent_at=c.last_sent_at if c else None,
        )


class AuthorizeUrlResponse(BaseModel):
    authorize_url: str = Field(serialization_alias="authorizeUrl")
