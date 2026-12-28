"""AI 포트 → AI 요약(주간·월간·연간). 만들기는 POST /summaries/generate 와 같은 규칙·한도."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.retrospective.application.dtos.summary_commands import RequestSummaryCommand
from app.retrospective.application.use_cases.request_summary import RequestSummaryUseCase
from app.retrospective.domain.models.retro_summary import RetroSummary
from app.retrospective.domain.models.value_objects import SummaryStatus, SummaryType
from app.retrospective.domain.repositories.repository import IRetroSummaryRepository
from app.retrospective.domain.utils.summary_period import calculate_summary_period
from app.retrospective.infrastructure.cache.summary_rate_limiter import SummaryRateLimiter
from app.settings.domain.repositories.repository import IUserSettingsRepository

_SUMMARIES = 60
# 이보다 오래 '만드는 중' 이면 멈춘 것으로 보고 다시 만들 수 있게 한다.
_BUSY_FOR = timedelta(minutes=30)
# 워커가 요청 커밋보다 먼저 돌면, 다시 만들기는 아직 '완성' 인 옛 행을 보고 조용히 끝나 PENDING 에
# 멈춘다(새 요약은 행이 없어 재시도한다). 커밋이 끝날 만큼 늦게 시작한다.
_START_DELAY_SECONDS = 3


def _summary_text(s: RetroSummary) -> str:
    """사용자가 고친 글이 있으면 그것 — 화면이 보여 주는 것과 같은 규칙."""
    return s.edited_content or (s.content.text if s.content else "")


def enqueue_summary(user_id: str, summary_id: str) -> None:
    from app.worker.tasks.generate_summary import generate_summary_task

    generate_summary_task.apply_async(
        args=[summary_id, user_id], queue="ai_tasks", priority=9, countdown=_START_DELAY_SECONDS
    )


class SummaryAdapter:
    def __init__(
        self,
        summary_repo: IRetroSummaryRepository,
        request_uc: RequestSummaryUseCase,
        limiter: SummaryRateLimiter,
        settings_repo: IUserSettingsRepository,
    ) -> None:
        self._repo = summary_repo
        self._request = request_uc
        self._limiter = limiter
        self._settings = settings_repo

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

    async def plan(self, user_id: str, summary_type: str, day: date) -> dict[str, Any]:
        kind = SummaryType(summary_type)
        settings = await self._settings.find_by_user_id(user_id)
        start, end = calculate_summary_period(kind, day, settings.week_start if settings else "mon")
        found = await self._repo.find_by_period(user_id, kind, start)
        usage = await self._limiter.get_usage(user_id, kind)
        current = None
        busy = False
        if found is not None and found.status == SummaryStatus.COMPLETED:
            current = {
                "id": found.id,
                "text": _summary_text(found),
                "edited": bool(found.edited_content),
            }
        elif found is not None and found.status != SummaryStatus.FAILED:
            busy = datetime.now(UTC) - (found.updated_at or found.created_at) < _BUSY_FOR
        return {
            "from": start.isoformat(),
            # 주 시작 요일을 바꾼 주처럼 길이가 다른 기존 요약은 그 기간 그대로 다시 만든다.
            "to": (found.period_end if found else end).isoformat(),
            "current": current,
            "busy": busy,
            "used": usage.used,
            "limit": usage.limit,
            "retry_after_seconds": usage.retry_after_seconds,
        }

    async def generate(self, user_id: str, summary_type: str, day: date, force: bool) -> str:
        summary = await self._request.execute(
            RequestSummaryCommand(
                user_id=user_id,
                summary_type=SummaryType(summary_type),
                period_start=day,
                force=force,
            )
        )
        if summary.status == SummaryStatus.PENDING:
            enqueue_summary(user_id, summary.id)
        return summary.id
