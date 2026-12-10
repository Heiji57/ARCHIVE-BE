"""AI 사용량 — 사용자별 하루·한 달 요청 수(사용자 tz 날짜). 규칙 기반 추천은 세지 않는다."""

from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.ai.application.services.learning import LearningService
from app.ai.domain.exceptions.exceptions import AiUsageLimitExceededException
from app.ai.domain.models.suggestion import AiUsageReport
from app.ai.domain.repositories.repository import IAiUsageRepository
from app.user.domain.repositories.repository import IUserRepository


class AiUsageService:
    def __init__(
        self,
        repo: IAiUsageRepository,
        user_repo: IUserRepository,
        day_limit: int,
        month_limit: int,
    ) -> None:
        self._repo = repo
        self._user_repo = user_repo
        self._day_limit = day_limit
        self._month_limit = month_limit

    async def tz(self, user_id: str) -> ZoneInfo:
        user = await self._user_repo.find_by_id(user_id)
        return ZoneInfo(user.timezone if user else "UTC")

    async def today_key(self, user_id: str, now: datetime | None) -> str:
        tz = await self.tz(user_id)
        return (now or datetime.now(UTC)).astimezone(tz).date().isoformat()

    async def report(self, user_id: str, now: datetime | None = None) -> AiUsageReport:
        today = await self.today_key(user_id, now)
        return AiUsageReport(
            day_used=await self._repo.requests_on(user_id, today),
            day_limit=self._day_limit,
            month_used=await self._repo.requests_in_month(user_id, today[:7]),
            month_limit=self._month_limit,
        )

    async def check(self, user_id: str, now: datetime | None = None) -> None:
        """한 번 더 부를 수 있는지. 넘으면 429 AI_USAGE_LIMIT_EXCEEDED."""
        r = await self.report(user_id, now)
        for scope, used, limit in (
            ("day", r.day_used, r.day_limit),
            ("month", r.month_used, r.month_limit),
        ):
            if used >= limit:
                raise AiUsageLimitExceededException(
                    f"AI {scope} quota exceeded.",
                    details=[{"scope": scope, "used": used, "limit": limit}],
                )

    async def reserve(self, user_id: str, now: datetime | None = None) -> None:
        """요청 한 번을 원자적으로 센다(넘으면 429 AI_USAGE_LIMIT_EXCEEDED).

        `check` 만으로는 동시 요청이 같은 사용량을 읽고 모두 통과한다 — 여기서는 그날 행을 잠근
        증가가 판정 기준이다. 넘으면 올린 1 을 되돌리고 거절한다(요청이 롤백되든 커밋되든 정확).
        """
        today = await self.today_key(user_id, now)
        day_used, month_used = await self._repo.reserve_request(user_id, today)
        for scope, used, limit in (
            ("day", day_used, self._day_limit),
            ("month", month_used, self._month_limit),
        ):
            if used > limit:
                await self._repo.add(user_id, today, -1, 0, 0)
                raise AiUsageLimitExceededException(
                    f"AI {scope} quota exceeded.",
                    details=[{"scope": scope, "used": used - 1, "limit": limit}],
                )

    async def record(
        self, user_id: str, input_tokens: int, output_tokens: int, now: datetime | None = None
    ) -> None:
        """토큰만 더한다 — 요청 수는 `reserve` 가 이미 셌다."""
        if not input_tokens and not output_tokens:
            return
        today = await self.today_key(user_id, now)
        await self._repo.add(user_id, today, 0, input_tokens, output_tokens)


class GetAiUsageUseCase:
    def __init__(self, usage: AiUsageService, learning: LearningService) -> None:
        self._usage = usage
        self._learning = learning

    async def execute(self, user_id: str, now: datetime | None = None) -> AiUsageReport:
        """사용량 + 최근 30일 추천 효과(보임·적용·넘김·되돌림·적용 후 그날 끝냄)."""
        now = now or datetime.now(UTC)
        report = await self._usage.report(user_id, now)
        local_now = now.astimezone(await self._usage.tz(user_id))
        return replace(report, learning=await self._learning.metrics(user_id, local_now))
