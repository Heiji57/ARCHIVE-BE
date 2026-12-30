from abc import ABC, abstractmethod
from datetime import date, datetime
from typing import Any

from app.ai.domain.models.ai_settings import AiMemory, AiSchedule, AiSettings
from app.ai.domain.models.conversation import ChatMessage, Conversation, Proposal
from app.ai.domain.models.learning import BehaviorEvent, BehaviorModel
from app.ai.domain.models.suggestion import Suggestion


class ISuggestionRepository(ABC):
    @abstractmethod
    async def list_for_date(self, user_id: str, date_key: str) -> list[Suggestion]: ...

    @abstractmethod
    async def list_resolved_since(self, user_id: str, from_date_key: str) -> list[Suggestion]:
        """그날 이후의 적용·넘김 행 — 놓친 할 일·습관에서 뺄 것을 정하는 기록."""
        ...

    @abstractmethod
    async def find_by_id(
        self, suggestion_id: str, user_id: str, for_update: bool = False
    ) -> Suggestion | None:
        """for_update 면 행을 잠근다 — 적용·되돌리기를 두 번 눌러도 한 번만 처리되게."""
        ...

    @abstractmethod
    async def insert_if_absent(self, suggestion: Suggestion) -> Suggestion:
        """같은 (날짜, 종류, 할 일) 행이 없으면 넣고, 있으면 그 행을 돌려준다.

        동시 요청이 먼저 넣었어도 유니크 위반 없이 한 행이 된다.
        """
        ...

    @abstractmethod
    async def save(self, suggestion: Suggestion) -> Suggestion: ...

    @abstractmethod
    async def update_payload_if_shown(
        self, suggestion_id: str, user_id: str, payload: dict[str, Any]
    ) -> Suggestion | None:
        """아직 `shown` 일 때만 payload 를 바꾼다(그사이 적용·넘김을 덮어쓰지 않게). 아니면 None."""
        ...


class IAiUsageRepository(ABC):
    @abstractmethod
    async def requests_on(self, user_id: str, date_key: str) -> int: ...

    @abstractmethod
    async def requests_in_month(self, user_id: str, month_prefix: str) -> int:
        """month_prefix = "YYYY-MM"."""
        ...

    @abstractmethod
    async def add(
        self, user_id: str, date_key: str, requests: int, input_tokens: int, output_tokens: int
    ) -> None:
        """그날 사용량에 더한다(행이 없으면 만든다)."""
        ...

    @abstractmethod
    async def reserve_request(self, user_id: str, date_key: str) -> tuple[int, int]:
        """그날 요청 수를 원자적으로 1 올리고 (그날 요청 수, 그달 요청 수)를 돌려준다 — 올린 뒤 값.

        그날 행을 잠그므로 같은 사용자의 동시 요청은 트랜잭션 커밋까지 줄을 선다.
        """
        ...


class IConversationRepository(ABC):
    @abstractmethod
    async def save(self, conversation: Conversation) -> Conversation: ...

    @abstractmethod
    async def find_by_id(self, conversation_id: str, user_id: str) -> Conversation | None: ...

    @abstractmethod
    async def list_by_user(self, user_id: str, limit: int = 50) -> list[Conversation]:
        """최근 대화순(updated_at, created_at 내림차순)."""
        ...

    @abstractmethod
    async def delete(self, conversation_id: str, user_id: str) -> None: ...

    @abstractmethod
    async def add_message(self, message: ChatMessage) -> ChatMessage: ...

    @abstractmethod
    async def list_messages(
        self, conversation_id: str, limit: int | None = None
    ) -> list[ChatMessage]:
        """오래된 순. limit 이 있으면 최근 limit 개."""
        ...


class IProposalRepository(ABC):
    @abstractmethod
    async def save(self, proposal: Proposal) -> Proposal: ...

    @abstractmethod
    async def find_by_id(
        self, proposal_id: str, user_id: str, for_update: bool = False
    ) -> Proposal | None:
        """for_update 면 행을 잠근다 — 적용·되돌리기를 두 번 눌러도 한 번만."""
        ...

    @abstractmethod
    async def list_by_conversation(self, conversation_id: str) -> list[Proposal]: ...


class IAiSettingsRepository(ABC):
    @abstractmethod
    async def find(self, user_id: str) -> AiSettings | None: ...

    @abstractmethod
    async def save(self, settings: AiSettings) -> AiSettings: ...

    @abstractmethod
    async def list_memories(self, user_id: str) -> list[AiMemory]: ...

    @abstractmethod
    async def add_memory(self, memory: AiMemory) -> AiMemory: ...

    @abstractmethod
    async def delete_memory(self, memory_id: str, user_id: str) -> bool:
        """지웠으면 True."""
        ...

    @abstractmethod
    async def list_schedules(self, user_id: str) -> list[AiSchedule]: ...

    @abstractmethod
    async def find_schedule(self, schedule_id: str, user_id: str) -> AiSchedule | None: ...

    @abstractmethod
    async def save_schedule(self, schedule: AiSchedule) -> AiSchedule: ...

    @abstractmethod
    async def delete_schedule(self, schedule_id: str, user_id: str) -> bool: ...

    @abstractmethod
    async def claim_run(self, schedule_id: str, run_date: date) -> bool:
        """오늘 실행 차례를 가져간다 — 아직 오늘 안 돌렸을 때만 True.

        원자적이고, 다른 필드(프롬프트·켜짐)는 건드리지 않는다.
        """
        ...

    @abstractmethod
    async def list_enabled_schedules(self) -> list[AiSchedule]:
        """모든 사용자의 켜진 예약 — 예약 dispatcher 용."""
        ...


class IAiRetentionRepository(ABC):
    @abstractmethod
    async def purge_older_than(self, user_id: str, before: datetime) -> int:
        """updated_at(없으면 created_at)이 before 이전인 대화를 지운다(메시지 함께). 적용 안 한
        제안(pending/dismissed)도 지운다 — 적용한 제안은 되돌리기 기록이라 남긴다. 지운 대화 수."""
        ...


class IBehaviorRepository(ABC):
    """행동 학습 기록과 통계 캐시."""

    @abstractmethod
    async def add_event(self, user_id: str, event: BehaviorEvent) -> None:
        """기록만 남긴다 — 통계 캐시 행은 건드리지 않는다(행 잠금·교착을 만들지 않게)."""
        ...

    @abstractmethod
    async def event_signature(self, user_id: str) -> str:
        """통계에 바로 영향을 주는 기록(보임·숨김 제외)의 "건수:마지막 id".

        기록이 늘거나 지워지면 달라진다 — 캐시가 낡았는지 이것으로 판단한다.
        """
        ...

    @abstractmethod
    async def delete_by_source(
        self, user_id: str, source: str, todo_ids: list[str] | None = None
    ) -> None:
        """적용(`data.source`)이 남긴 할 일 기록을 지운다 — 되돌리기. todo_ids 면 그 할 일만."""
        ...

    @abstractmethod
    async def delete_done(self, user_id: str, todo_id: str, day: str) -> None:
        """그 할 일의 그날(`data.day`) 출처 없는 끝냄 기록을 지운다 — 다시 열었을 때."""
        ...

    @abstractmethod
    async def list_events_since(self, user_id: str, since: datetime) -> list[BehaviorEvent]:
        """오래된 순."""
        ...

    @abstractmethod
    async def find_model(self, user_id: str) -> tuple[BehaviorModel, datetime, str] | None:
        """(모델, 계산 시각, 캐시 키) 또는 없으면 None."""
        ...

    @abstractmethod
    async def save_model(
        self,
        user_id: str,
        model: BehaviorModel,
        computed_at: datetime,
        key: str,
        signature: str,
    ) -> bool:
        """사용자별 잠금을 잡고 기록 서명이 아직 `signature`(계산 전에 읽은 값)일 때만 저장한다.

        계산하는 사이 기록이 바뀌었으면(특히 `reset` 이 커밋됨) 저장하지 않고 False — 지운 기록의
        통계를 되살리지 않는다. 잠금은 트랜잭션 끝까지 — `reset` 과 순서가 정해진다.
        """
        ...

    @abstractmethod
    async def reset(self, user_id: str) -> None:
        """기록과 통계를 모두 지운다(`save_model` 과 같은 사용자별 잠금을 먼저 잡는다)."""
        ...

    @abstractmethod
    async def purge_before(self, before: datetime) -> int:
        """모든 사용자의 before 이전 기록을 지운다(보관 기간). 지운 수."""
        ...
