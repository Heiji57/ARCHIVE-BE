"""AI 요약 제안 — 만들기·다시 만들기. 완료는 요약 쪽(SSE·알림)이 알린다."""

from datetime import date
from typing import Any

from app.ai.application.ports import SummaryPort
from app.ai.domain.models.conversation import Proposal


class SummaryGenerateApplier:
    """시작한 생성은 되돌리지 않는다. 항목은 늘 하나 — 생성 횟수는 롤백되지 않는다."""

    def __init__(self, summaries: SummaryPort) -> None:
        self._summaries = summaries

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        after, before = item["after"], item["before"]
        plan = await self._summaries.plan(
            user_id, after["summary_type"], date.fromisoformat(after["from"])
        )
        current = plan["current"]
        # 그사이 만들어졌거나, 만드는 중이거나, 사용자가 고친 글이 있으면 덮어쓰지 않는다.
        return bool(
            plan["busy"]
            or plan["from"] != after["from"]
            or (current and current["text"]) != (before and before["content"])
        )

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        after = item["after"]
        summary_id = await self._summaries.generate(
            user_id,
            after["summary_type"],
            date.fromisoformat(after["from"]),
            force=item["before"] is not None,
        )
        return {"summary_id": summary_id, "created": item["before"] is None}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        return False
