"""AI 포트 → AI 요약(주간·월간·연간) 읽기."""

from datetime import date
from typing import Any

from app.retrospective.domain.models.retro_summary import RetroSummary
from app.retrospective.domain.models.value_objects import SummaryStatus, SummaryType
from app.retrospective.domain.repositories.repository import IRetroSummaryRepository

_SUMMARIES = 60


def _summary_text(s: RetroSummary) -> str:
    """사용자가 고친 글이 있으면 그것 — 화면이 보여 주는 것과 같은 규칙."""
    return s.edited_content or (s.content.text if s.content else "")


class SummaryAdapter:
    def __init__(self, summary_repo: IRetroSummaryRepository) -> None:
        self._repo = summary_repo

    @staticmethod
    def _row(s: RetroSummary) -> dict[str, Any]:
        return {
            "id": s.id,
            "type": s.summary_type.value,
            "from": s.period_start.isoformat(),
            "to": s.period_end.isoformat(),
            "folder_id": s.folder_id,
            "text": _summary_text(s),
        }

    async def list_range(
        self, user_id: str, summary_type: str | None, start: date, end: date
    ) -> list[dict[str, Any]]:
        kind = SummaryType(summary_type) if summary_type else None
        rows, _ = await self._repo.find_page(user_id, kind, 1, _SUMMARIES, None, start, end)
        return [self._row(s) for s in rows if s.status == SummaryStatus.COMPLETED]

    async def get(self, user_id: str, summary_id: str) -> dict[str, Any] | None:
        found = await self._repo.find_by_id(summary_id, user_id)
        return self._row(found) if found and found.status == SummaryStatus.COMPLETED else None
