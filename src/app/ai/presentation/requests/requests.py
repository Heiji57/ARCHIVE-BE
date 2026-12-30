import re
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


class ApplySuggestionRequest(BaseModel):
    """`actionCode` 로 고르는 것을 권한다 — 학습으로 버튼 순서가 바뀔 수 있다.

    둘 다 보내면 그 위치의 code 가 같아야 한다(다르면 422). 둘 다 없으면 첫 버튼.
    """

    action_index: int | None = Field(default=None, ge=0, alias="actionIndex")
    action_code: str | None = Field(default=None, max_length=32, alias="actionCode")

    model_config = {"populate_by_name": True}


def _unique_ids(v: list[str]) -> list[str]:
    if len(set(v)) != len(v):
        raise ValueError("suggestionIds must be unique")
    return v


class UndoSuggestionsBatchRequest(BaseModel):
    """한 번에 되돌릴 추천 1~100개(중복 불가)."""

    suggestion_ids: Annotated[list[str], AfterValidator(_unique_ids)] = Field(
        min_length=1, max_length=100, alias="suggestionIds"
    )

    model_config = {"populate_by_name": True}


class ApplySuggestionsBatchRequest(UndoSuggestionsBatchRequest):
    """여러 추천에 같은 행동(`actions[].code`)을 한 번에."""

    action_code: str = Field(max_length=32, alias="actionCode")


class DismissSuggestionRequest(BaseModel):
    """넘긴 이유(선택) — 학습 무게만 바꾼다. 본문 없이 보내도 된다."""

    reason: Literal["not_now", "not_needed", "wrong_time"] | None = None


class CreateConversationRequest(BaseModel):
    title: str = Field(default="", max_length=60)


def _not_blank(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("must not be blank")
    return v


class RetroInterviewReply(BaseModel):
    """회고 질문 카드의 대답 — `context.retroInterview`. 답하지 않은 질문은 빼거나 null 로."""

    id: str = Field(min_length=1, max_length=64)
    answers: dict[
        Annotated[str, Field(max_length=16)], Annotated[str, Field(max_length=1000)] | int | None
    ] = Field(default_factory=dict, max_length=10)
    skip: bool = False


class PostMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _not_blank(v)

    # FE 화면 맥락(선택한 날짜, 보고 있던 할 일 등) — 서버는 저장만 한다(1차).
    # `retroInterview` 만 읽는다 — 회고 질문의 대답·건너뛰기.
    context: dict[str, Any] | None = None

    @field_validator("context")
    @classmethod
    def _context(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return None
        if v.get("retroInterview") is not None:
            try:
                reply = RetroInterviewReply.model_validate(v["retroInterview"])
            except ValidationError as e:
                raise ValueError(f"invalid retroInterview: {e.errors()[0]['msg']}") from e
            v = {**v, "retroInterview": reply.model_dump()}
        return v


class ApplyProposalRequest(BaseModel):
    """고른 항목만(시안의 넣음/뺌). 생략하면 전부."""

    item_keys: list[str] | None = Field(default=None, alias="itemKeys")
    # 제안의 provenance.tainted 가 true 면(다른 사람이 쓴 데이터를 읽은 뒤 만든 제안) 사용자가 경고를
    # 본 뒤 true 로 보내야 적용된다.
    confirm_untrusted: bool = Field(default=False, alias="confirmUntrusted")

    model_config = {"populate_by_name": True}


_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SOURCES = {"calendar", "todo", "retro", "github"}


class PatchAiSettingsRequest(BaseModel):
    """`PATCH /ai/settings` — 보낸 필드만. tools 는 보낸 출처만 바뀐다."""

    pet_enabled: bool | None = Field(default=None, alias="petEnabled")
    tools: dict[str, bool] | None = None
    answer_length: Literal["short", "normal", "detail"] | None = Field(
        default=None, alias="answerLength"
    )
    deep_search: bool | None = Field(default=None, alias="deepSearch")
    memory_enabled: bool | None = Field(default=None, alias="memoryEnabled")
    retention_days: Literal[0, 30, 90, 365] | None = Field(default=None, alias="retentionDays")
    learning_enabled: bool | None = Field(default=None, alias="learningEnabled")

    model_config = {"populate_by_name": True}

    @field_validator("tools")
    @classmethod
    def _tools(cls, v: dict[str, bool] | None) -> dict[str, bool] | None:
        if v is not None and set(v) - _SOURCES:
            raise ValueError(f"tools keys must be among {sorted(_SOURCES)}")
        return v

    def provided(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.model_fields_set if getattr(self, k) is not None}


class AddMemoryRequest(BaseModel):
    text: str = Field(min_length=1, max_length=200)

    @field_validator("text")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _not_blank(v)


class ScheduleRepeat(BaseModel):
    unit: Literal["day", "week"]
    weekdays: list[int] | None = None  # 0(일)~6(토), unit=week 일 때 필수
    at: str  # HH:mm (사용자 tz)

    @field_validator("at")
    @classmethod
    def _at(cls, v: str) -> str:
        if not _HHMM.fullmatch(v):
            raise ValueError("at must be HH:mm")
        return v

    @model_validator(mode="after")
    def _weekdays(self) -> "ScheduleRepeat":
        if self.unit == "week":
            days = self.weekdays or []
            if not days or any(d < 0 or d > 6 for d in days) or len(set(days)) != len(days):
                raise ValueError("weekdays must be unique 0(Sun)~6(Sat) for unit=week")
        return self


class CreateScheduleRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=1000)
    repeat: ScheduleRepeat
    enabled: bool = True


class UpdateScheduleRequest(BaseModel):
    prompt: str | None = Field(default=None, min_length=1, max_length=1000)
    repeat: ScheduleRepeat | None = None
    enabled: bool | None = None

    def provided(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k in self.model_fields_set:
            v = getattr(self, k)
            if v is not None:
                out[k] = v.model_dump(exclude_none=True) if isinstance(v, ScheduleRepeat) else v
        return out
