from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from app.ai.application.services.proposal_view import proposal_provenance
from app.ai.domain.models.ai_settings import AiMemory, AiSchedule, AiSettings
from app.ai.domain.models.conversation import ChatMessage, Conversation, Proposal
from app.ai.domain.models.learning import LearningMetrics
from app.ai.domain.models.suggestion import AiUsageReport, Suggestion
from app.ai.domain.services.retro_interview import interview_of, reply_of


class SuggestionActionResponse(BaseModel):
    label: str
    patch: dict[str, Any]  # PATCH /todos/{id} 본문 모양 — FE 는 보여 주기만 하고 적용은 서버가 한다
    # to_today | to_tomorrow | schedule | mark_done | add(만들 할 일) | drop(옛 행, patch 비어 있음)
    code: str


class SuggestionResponse(BaseModel):
    id: str
    kind: str
    # habit 은 적용 전 null(아직 없는 할 일), 적용하면 만든 할 일 id
    todo_id: str | None = Field(serialization_alias="todoId")
    title: str
    reason: str
    # overdue | overdue_usual_time | habit | overdue_deferred(옛 행) | free_slot |
    # free_slot_usual_time | free_slot_usual_length | commit_match
    reason_code: str = Field(serialization_alias="reasonCode")
    learned: bool  # 행동 학습 값이 순서·시각·길이·문구에 쓰였는지
    slot: dict[str, str] | None = None  # {start, end} ISO — 캘린더 흐린 칸
    actions: list[SuggestionActionResponse]
    status: str

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, s: Suggestion) -> "SuggestionResponse":
        return cls(
            id=s.id,
            kind=s.kind,
            todo_id=(s.applied or {}).get("todo_id") if s.kind == "habit" else s.todo_id,
            title=s.payload.get("title", ""),
            reason=s.payload.get("reason", ""),
            reason_code=s.payload.get("reason_code") or s.kind,
            learned=bool(s.payload.get("learned")),
            slot=s.payload.get("slot"),
            actions=[
                SuggestionActionResponse(label=a.label, patch=a.patch, code=a.code)
                for a in s.actions
            ],
            status=s.status,
        )


class ApplySuggestionResponse(BaseModel):
    suggestion: SuggestionResponse
    todo_id: str = Field(serialization_alias="todoId")  # 바뀐 할 일(가상 회차였으면 새 id)
    undo_token: str = Field(serialization_alias="undoToken")  # POST /ai/suggestions/{id}/undo 의 id

    model_config = {"populate_by_name": True}


class ApplySuggestionsBatchResponse(BaseModel):
    suggestions: list[SuggestionResponse]  # 요청 순서
    todo_ids: list[str] = Field(serialization_alias="todoIds")  # 바뀌거나 만든 할 일, 요청 순서

    model_config = {"populate_by_name": True}


class UndoSuggestionsBatchResponse(BaseModel):
    suggestions: list[SuggestionResponse]  # 요청 순서


class UsageWindowResponse(BaseModel):
    used: int
    limit: int


class LearningMetricsResponse(BaseModel):
    """최근 30일 추천 효과. 비율은 분모가 0 이면 null."""

    enabled: bool
    ready: bool  # 순서·노출에 학습을 쓰기 시작했는지(추천 반응 20건 이상)
    shown: int
    applied: int
    dismissed: int
    undone: int
    done_after_apply: int = Field(serialization_alias="doneAfterApply")
    # 반응 수는 추천마다 마지막 반응 하나(적용 → 되돌림이면 되돌림만)
    accept_rate: float | None = Field(serialization_alias="acceptRate")  # 적용 / 보임
    undo_rate: float | None = Field(serialization_alias="undoRate")  # 되돌림 / (적용 + 되돌림)
    done_after_apply_rate: float | None = Field(serialization_alias="doneAfterApplyRate")

    model_config = {"populate_by_name": True}

    @classmethod
    def from_metrics(cls, m: LearningMetrics) -> "LearningMetricsResponse":
        def ratio(a: int, b: int) -> float | None:
            return round(a / b, 3) if b else None

        return cls(
            enabled=m.enabled,
            ready=m.ready,
            shown=m.shown,
            applied=m.applied,
            dismissed=m.dismissed,
            undone=m.undone,
            done_after_apply=m.done_after_apply,
            accept_rate=ratio(m.applied, m.shown),
            undo_rate=ratio(m.undone, m.applied + m.undone),
            done_after_apply_rate=ratio(m.done_after_apply, m.applied),
        )


class AiUsageResponse(BaseModel):
    day: UsageWindowResponse
    month: UsageWindowResponse
    learning: LearningMetricsResponse | None = None

    @classmethod
    def from_report(cls, r: AiUsageReport) -> "AiUsageResponse":
        return cls(
            day=UsageWindowResponse(used=r.day_used, limit=r.day_limit),
            month=UsageWindowResponse(used=r.month_used, limit=r.month_limit),
            learning=LearningMetricsResponse.from_metrics(r.learning) if r.learning else None,
        )


class ConversationResponse(BaseModel):
    id: str
    title: str
    created_at: datetime = Field(serialization_alias="createdAt")
    updated_at: datetime | None = Field(serialization_alias="updatedAt")

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, c: Conversation) -> "ConversationResponse":
        return cls(id=c.id, title=c.title, created_at=c.created_at, updated_at=c.updated_at)


class MessageResponse(BaseModel):
    id: str
    role: str
    content: str
    tool_calls: list[dict[str, Any]] = Field(serialization_alias="toolCalls")
    # 답(assistant)이 회고 질문이면 {id, round, retros, questions} — 화면은 content 대신 카드로.
    interview: dict[str, Any] | None = None
    # 사용자 메시지가 카드로 보낸 대답이면 {id, answers, skip}
    retro_interview: dict[str, Any] | None = Field(
        default=None, serialization_alias="retroInterview"
    )
    created_at: datetime = Field(serialization_alias="createdAt")

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, m: ChatMessage) -> "MessageResponse":
        return cls(
            id=m.id,
            role=m.role,
            content=m.content,
            tool_calls=m.tool_calls,
            interview=interview_of(m),
            retro_interview=reply_of(m),
            created_at=m.created_at,
        )


class ProposalResponse(BaseModel):
    id: str
    kind: str
    summary: str
    # [{key, todoId, title, before, after, clash}]
    # after 의 시각은 UTC ISO, clash 는 같은 시간에 이미 있는 할 일 id
    items: list[dict[str, Any]]
    status: str
    applied: dict[str, Any] | None = None
    # false 면 되돌리기 버튼을 두지 않는다(GitHub 로 보낸 회고, 합친 태그)
    undoable: bool
    conversation_id: str | None = Field(default=None, serialization_alias="conversationId")
    # {tainted, sources, flagged, unattended} — 다른 사람이 쓴 데이터를 읽은 뒤 만든 제안이면
    # tainted=true. 화면은 경고를 띄우고 항목을 하나씩 확인하게 한다.
    provenance: dict[str, Any]

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, p: Proposal) -> "ProposalResponse":
        return cls(
            id=p.id,
            kind=p.kind,
            summary=p.payload.get("summary", ""),
            items=p.items,
            status=p.status,
            applied=p.applied,
            undoable=p.undoable,
            conversation_id=p.conversation_id,
            provenance=proposal_provenance(p),
        )


class UndoProposalResponse(BaseModel):
    proposal: ProposalResponse
    skipped: list[str]  # 적용 뒤 사용자가 고쳐서 되돌리지 않은 항목 key


class AiSettingsResponse(BaseModel):
    pet_enabled: bool = Field(serialization_alias="petEnabled")
    tools: dict[str, bool]
    confirm_mode: str = Field(serialization_alias="confirmMode")
    answer_length: str = Field(serialization_alias="answerLength")
    deep_search: bool = Field(serialization_alias="deepSearch")
    memory_enabled: bool = Field(serialization_alias="memoryEnabled")
    retention_days: int = Field(serialization_alias="retentionDays")
    learning_enabled: bool = Field(serialization_alias="learningEnabled")

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, s: AiSettings) -> "AiSettingsResponse":
        return cls(
            pet_enabled=s.pet_enabled,
            tools=s.tools,
            confirm_mode=s.confirm_mode,
            answer_length=s.answer_length,
            deep_search=s.deep_search,
            memory_enabled=s.memory_enabled,
            retention_days=s.retention_days,
            learning_enabled=s.learning_enabled,
        )


class MemoryResponse(BaseModel):
    id: str
    text: str
    created_at: datetime = Field(serialization_alias="createdAt")

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, m: AiMemory) -> "MemoryResponse":
        return cls(id=m.id, text=m.text, created_at=m.created_at)


class ScheduleResponse(BaseModel):
    id: str
    prompt: str
    repeat: dict[str, Any]
    enabled: bool
    last_run_date: str | None = Field(serialization_alias="lastRunDate")
    created_at: datetime = Field(serialization_alias="createdAt")

    model_config = {"populate_by_name": True}

    @classmethod
    def from_entity(cls, s: AiSchedule) -> "ScheduleResponse":
        return cls(
            id=s.id,
            prompt=s.prompt,
            repeat=s.repeat,
            enabled=s.enabled,
            last_run_date=s.last_run_date.isoformat() if s.last_run_date else None,
            created_at=s.created_at,
        )
