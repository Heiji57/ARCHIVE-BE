from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ScheduleSettingsRequest(BaseModel):
    enabled: bool | None = None
    lead_minutes: Literal[0, 5, 10, 30] | None = Field(default=None, alias="leadMinutes")
    model_config = ConfigDict(populate_by_name=True)


class FreeSlotSettingsRequest(BaseModel):
    enabled: bool | None = None


class RetroSettingsRequest(BaseModel):
    enabled: bool | None = None
    at: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


class UpdateChatConnectionRequest(BaseModel):
    """보낸 필드만 바꾼다. null 은 '보내지 않음' 과 같다."""

    schedule: ScheduleSettingsRequest | None = None
    free_slot: FreeSlotSettingsRequest | None = Field(default=None, alias="freeSlot")
    retro: RetroSettingsRequest | None = None
    model_config = ConfigDict(populate_by_name=True)

    def changes(self) -> dict[str, object]:
        """ChatConnection 필드 이름으로."""
        sent: dict[str, object | None] = {}
        if self.schedule:
            sent["schedule_enabled"] = self.schedule.enabled
            sent["lead_minutes"] = self.schedule.lead_minutes
        if self.free_slot:
            sent["free_slot_enabled"] = self.free_slot.enabled
        if self.retro:
            sent["retro_enabled"] = self.retro.enabled
            sent["retro_at"] = self.retro.at
        return {k: v for k, v in sent.items() if v is not None}
