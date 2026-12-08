"""내보내기(12 §2) — 요청·상태 조회. 파일 만들기는 worker.build_export."""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.data.domain.exceptions.exceptions import (
    ExportDailyLimitException,
    ExportExpiredException,
    ExportInProgressException,
    ExportNotFoundException,
)
from app.data.domain.models.export import (
    EXPORT_DAILY_LIMIT,
    EXPORT_STUCK_AFTER,
    ExportFormat,
    ExportJob,
    ExportScope,
)
from app.data.domain.repositories.repository import IExportRepository
from app.shared.domain.utils.id import generate_id
from app.user.domain.repositories.repository import IUserRepository

_DAY_SECONDS = 86400


class RequestExportUseCase:
    def __init__(self, repo: IExportRepository) -> None:
        self._repo = repo

    async def execute(
        self,
        user_id: str,
        scopes: list[ExportScope],
        fmt: ExportFormat,
        now: datetime | None = None,
    ) -> ExportJob:
        now = now or datetime.now(UTC)
        pending = await self._repo.find_pending(user_id)
        if pending is not None and not _is_stuck(pending, now):
            raise ExportInProgressException()
        # 한도는 멈춘 작업을 닫기 전에 본다 — 에러 응답은 요청 트랜잭션을 롤백하므로(develop.md
        # §16) 닫은 뒤 429 를 던지면 닫기도 사라진다. 멈춘 작업은 조회 때도 실패로 보인다(_check).
        since = datetime.fromtimestamp(now.timestamp() - _DAY_SECONDS, UTC)
        if await self._repo.count_since(user_id, since) >= EXPORT_DAILY_LIMIT:
            raise ExportDailyLimitException(
                details=[{"limit": EXPORT_DAILY_LIMIT, "windowSeconds": _DAY_SECONDS}]
            )
        if pending is not None:
            # 워커가 죽어 영원히 pending 인 작업이 새 요청을 막지 않게 — 실패로 닫는다.
            await self._repo.save(replace(pending, status="failed"))
        job = ExportJob(
            id=generate_id("exp"),
            user_id=user_id,
            scopes=list(dict.fromkeys(scopes)),
            format=fmt,
            status="pending",
            created_at=now,
        )
        await self._repo.add(job)
        return job


@dataclass(frozen=True)
class ExportDownload:
    job: ExportJob
    created_on: date  # 요청한 날 — 사용자 tz 기준(파일 이름에 쓴다)


class GetExportUseCase:
    def __init__(self, repo: IExportRepository, user_repo: IUserRepository) -> None:
        self._repo = repo
        self._user_repo = user_repo

    async def execute(self, user_id: str, export_id: str, now: datetime | None = None) -> ExportJob:
        return _check(await self._repo.get(export_id, user_id), now)

    async def execute_by_id(self, export_id: str, now: datetime | None = None) -> ExportDownload:
        """서명 토큰으로 이미 소유가 확인된 내려받기 경로. 지운 계정의 링크는 막는다."""
        job = _check(await self._repo.get(export_id), now)
        user = await self._user_repo.find_by_id(job.user_id)
        if user is None:
            raise ExportNotFoundException()
        return ExportDownload(job, _local_date(job.created_at, user.timezone))


def _local_date(at: datetime, tz: str) -> date:
    try:
        return at.astimezone(ZoneInfo(tz)).date()
    except (ZoneInfoNotFoundError, ValueError):
        return at.astimezone(UTC).date()


def _is_stuck(job: ExportJob, now: datetime) -> bool:
    return job.status == "pending" and now - job.created_at >= EXPORT_STUCK_AFTER


def _check(job: ExportJob | None, now: datetime | None) -> ExportJob:
    if job is None:
        raise ExportNotFoundException()
    now = now or datetime.now(UTC)
    if job.is_expired(now):
        raise ExportExpiredException()
    if _is_stuck(job, now):
        # 워커가 죽어 멈춘 작업 — 다음 요청이 닫기 전에도 '진행 중' 으로 보이지 않게(읽기만).
        return replace(job, status="failed")
    return job
