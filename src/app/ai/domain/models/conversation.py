from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from app.shared.domain.models.base import BaseEntity

ProposalKind = Literal[
    "add",  # 새 할 일
    "move",  # 할 일 날짜·시간
    "todo_update",  # 할 일 제목·상태·마감·태그
    "todo_delete",  # 할 일을 휴지통으로
    "retro_draft",  # 새 회고(일간·주간)
    "retro_edit",  # 있는 회고의 섹션 고치기
    "retro_delete",  # 회고를 휴지통으로
    "tag_rename",  # 태그 이름 바꾸기·합치기
    "tag_delete",  # 모든 할 일에서 태그 빼기
    "folder_move",  # 회고를 폴더로
    "retro_push",  # 회고를 GitHub 로(되돌릴 수 없음)
    "summary_generate",  # AI 요약 만들기·다시 만들기(되돌릴 수 없음)
]
ProposalStatus = Literal["pending", "applied", "dismissed", "undone"]


@dataclass(kw_only=True)
class Conversation(BaseEntity):
    user_id: str
    title: str = ""


@dataclass(kw_only=True)
class ChatMessage(BaseEntity):
    conversation_id: str
    role: Literal["user", "assistant"]
    content: str
    # assistant 차례에서 부른 도구 기록(이름·인자·결과 요약) — 대화 기록 화면과 디버깅용
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    context: dict[str, Any] | None = None  # 사용자 메시지에 FE 가 붙인 화면 맥락(선택한 날짜 등)


@dataclass(kw_only=True)
class Proposal(BaseEntity):
    """AI 가 만든 변경 제안. 사용자가 적용하기 전에는 아무것도 바뀌지 않는다.

    payload = {summary, items: [{key, todoId, title, before, after, clash, …}], provenance}
      항목에 붙을 수 있는 것: entryId(회고), effects(["google_calendar"] — Google 일정도 바뀐다),
      undoable(false 면 되돌릴 수 없다)
    applied = {item_key: {todo_id|entry_id, created: bool, previous: {...}, after: {...}}}
    """

    user_id: str
    conversation_id: str | None
    kind: ProposalKind
    payload: dict[str, Any] = field(default_factory=dict)
    status: ProposalStatus = "pending"
    applied: dict[str, Any] | None = None
    applied_at: datetime | None = None

    @property
    def items(self) -> list[dict[str, Any]]:
        return list(self.payload.get("items", []))

    @property
    def undoable(self) -> bool:
        """되돌릴 수 있는 항목이 하나라도 있는지. 적용한 뒤에는 적용한 항목만 본다."""
        items = [i for i in self.items if self.applied is None or i["key"] in self.applied]
        return any(i.get("undoable", True) for i in items)
