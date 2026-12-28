"""대화 한 차례의 상태 — 도구 루프(agent.py)와 도구(tools/)가 함께 쓴다."""

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.ai.application.ports import (
    CommitPort,
    EventSink,
    RetroPort,
    TodoPort,
    WorkspacePorts,
)
from app.ai.domain.models.conversation import ChatMessage
from app.ai.domain.repositories.repository import IProposalRepository
from app.ai.domain.services.untrusted import EXTERNAL_SOURCES, Scan
from app.settings.domain.models.user_settings import UserSettings


def lang_of(locale: str | None) -> str:
    """진행 문장·안내 문구 언어 — ko 아니면 en."""
    base = (locale or "ko").split("-")[0].split("_")[0].lower()
    return base if base in ("ko", "en") else "en"


@dataclass
class TokenMeter:
    """한 차례에서 지금까지 쓴 토큰 — 차례가 중간에 실패해도 쓴 만큼은 기록하려고."""

    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class AgentContext:
    user_id: str
    conversation_id: str | None
    settings: UserSettings
    tz: ZoneInfo
    now: datetime
    todos: TodoPort
    commits: CommitPort
    retros: RetroPort
    proposals: IProposalRepository
    sink: EventSink
    workspace: WorkspacePorts = field(default_factory=WorkspacePorts)
    enabled_sources: frozenset[str] = frozenset({"calendar", "todo", "retro", "github"})
    memories: list[str] = field(default_factory=list)
    answer_length: str = "normal"
    meter: TokenMeter = field(default_factory=TokenMeter)
    # 사람이 보지 않는 실행(예약) — 외부 데이터(초대 일정·커밋)를 넘기지 않고 제안 한도를 좁힌다.
    unattended: bool = False
    # 고정 프롬프트 차례(메신저 회고 알림)의 도구 허용 목록. 있으면 그 도구만 넘기고, 목록에 있는
    # 도구는 예약 실행에서 빼는 것(list_commits)이라도 넘긴다. None 이면 평소 규칙.
    allowed_tools: frozenset[str] | None = None
    # 허용 목록 차례에서 작성자를 가릴 수 없는 커밋을 읽었는지 — 제안 provenance 에 남긴다.
    unverified_commits: bool = False
    # 이 차례에 모델에 넣은 데이터의 출처·탐지 결과.
    scan: Scan = field(default_factory=Scan)
    # 이 차례에 만든 제안 항목 수 — 오염된 차례의 한도는 제안 하나가 아니라 차례 전체에 건다.
    proposed_items: int = 0
    proposed_retros: int = 0  # 회고 초안·수정은 따로 센다
    proposal_ids: list[str] = field(default_factory=list)
    # 모델이 보는 만큼의 대화 기록 — 회고 인터뷰를 거쳤는지 여기서 확인한다(run_turn 이 채운다).
    history: list[ChatMessage] = field(default_factory=list)
    # 이 차례에 물은 회고 질문 — 있으면 차례를 끝내고 사용자의 대답을 기다린다.
    interview: dict[str, Any] | None = None

    @property
    def today(self) -> date:
        return self.now.astimezone(self.tz).date()

    @property
    def lang(self) -> str:
        return lang_of(self.settings.locale)

    @property
    def hidden_origins(self) -> frozenset[str]:
        """사람이 보지 않는 실행에 넘기지 않는 할 일·회고 출처. 고정 프롬프트 차례(메신저 회고
        알림 — `allowed_tools`)는 커밋을 직접 읽으므로 같은 신뢰인 `ai_commit` 은 읽는다."""
        if self.allowed_tools is None:
            return EXTERNAL_SOURCES
        return EXTERNAL_SOURCES - {"ai_commit"}

    @property
    def restricted(self) -> bool:
        """제안 한도를 좁힐 차례 — 외부 데이터를 읽었거나 사람이 보지 않는다."""
        return self.unattended or self.scan.tainted
