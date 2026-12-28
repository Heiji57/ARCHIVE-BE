"""제안 종류마다 하나씩 — 적용 전 확인, 적용, 되돌리기. 고르는 곳은 `appliers/__init__.py`."""

from datetime import datetime
from typing import Any, Protocol

from app.ai.domain.models.conversation import Proposal


class ProposalApplier(Protocol):
    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        """제안이 본 값과 지금 값이 달라 적용하면 안 되는지. 모든 항목을 본 뒤에 적용한다."""
        ...

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        """항목 하나를 적용하고 되돌리기에 필요한 기록을 돌려준다. origin 은 오염된 제안이면
        `ai_tainted`(커밋만 읽은 회고는 `ai_commit`)
        — 만들거나 고친 글에 남겨 다음 차례가 '사용자가 쓴 데이터' 로 읽지 않게."""
        ...

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        """되돌렸으면 True. 적용 뒤 사용자가 고쳤거나 되돌릴 수 없으면 건드리지 않고 False."""
        ...


def proposal_source(proposal: Proposal) -> str:
    """할 일 기록에 남기는 출처 — 되돌리면 이 출처의 학습 기록을 지운다."""
    return f"proposal:{proposal.id}"


def parse_dt(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None
