"""worker.drain_calendar_deletes (1분) — 앱에서 지운 할 일의 Google 일정을 지운다.

할 일을 지우는 트랜잭션이 `calendar_delete_outbox` 에 적어 둔 것만 처리한다 — 그 트랜잭션이
롤백되면 행도 없으니 Google 일정이 지워지지 않는다. 실패(장애·속도 제한·재연결 필요)는 간격을 늘려
다시, 24시간이 지나면 포기한다(`worker/outbox.py`). 이미 없는 일정(404)은 성공이다.
"""

import asyncio
from collections import defaultdict
from datetime import UTC, datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.google_calendar.application.services.token_manager import ensure_valid_access_token
from app.google_calendar.domain.exceptions.exceptions import (
    CalendarApiUnavailableException,
    CalendarReauthRequiredException,
)
from app.google_calendar.infrastructure.api.google_calendar_client import GoogleCalendarApiClient
from app.google_calendar.infrastructure.persistence.repositories.calendar_connection_repo import (
    GoogleCalendarConnectionRepository,
)
from app.shared.infrastructure.config.settings import get_settings
from app.todo.infrastructure.persistence.models.calendar_delete_outbox_model import (
    CalendarDeleteOutboxModel,
)
from app.todo.infrastructure.persistence.repositories.calendar_delete_outbox_repo import (
    CalendarDeleteOutboxRepository,
)
from app.worker.celery_app import celery_app
from app.worker.db import get_worker_session_factory
from app.worker.outbox import BATCH, run_one

_log = structlog.get_logger(__name__)

_USER_CONCURRENCY = 5


async def _delete_by_todo(api_client: GoogleCalendarApiClient, token: str, todo_id: str) -> None:
    """일정 id 를 못 받은 것 — 일정에 남긴 할 일 표시로 찾아 지운다. 없으면 만들어지지 않은 것."""
    deleted: set[str] = set()
    while gid := await api_client.find_event_id_by_archive_todo_id(token, todo_id, deleted):
        await api_client.delete_event(token, gid)
        deleted.add(gid)


async def _drain_user(
    factory: async_sessionmaker[AsyncSession],
    api_client: GoogleCalendarApiClient,
    user_id: str,
    row_ids: list[str],
    now: datetime,
) -> None:
    async with factory.begin() as session:
        conn_repo = GoogleCalendarConnectionRepository(session)
        conn = await conn_repo.find_by_user_id(user_id)
        if conn is None:
            # 연결을 끊었다 — 지울 권한이 없다. Google 에 남는 일정은 어쩔 수 없다.
            await CalendarDeleteOutboxRepository(session).drop_all(user_id)
            return
        try:
            token = await ensure_valid_access_token(conn, api_client, conn_repo, now)
        except CalendarApiUnavailableException:
            token = None

    async def send(row: CalendarDeleteOutboxModel) -> bool:
        if token is None:
            return False
        try:
            if row.google_event_id:
                await api_client.delete_event(token, row.google_event_id)
            elif row.todo_id:
                await _delete_by_todo(api_client, token, row.todo_id)
        except (CalendarApiUnavailableException, CalendarReauthRequiredException) as e:
            _log.warning(
                "calendar.delete_event.failed",
                user_id=user_id,
                gid=row.google_event_id,
                todo_id=row.todo_id,
                code=e.code,
                error=e.message,
            )
            return False
        return True

    for row_id in row_ids:
        await run_one(factory, CalendarDeleteOutboxRepository, row_id, now, send)


async def drain(
    factory: async_sessionmaker[AsyncSession],
    api_client: GoogleCalendarApiClient,
    now: datetime,
) -> None:
    async with factory.begin() as session:
        due = await CalendarDeleteOutboxRepository(session).find_due(now, BATCH)
    by_user: dict[str, list[str]] = defaultdict(list)
    for row in due:
        by_user[row.user_id].append(row.id)

    semaphore = asyncio.Semaphore(_USER_CONCURRENCY)

    async def one(user_id: str, row_ids: list[str]) -> None:
        async with semaphore:
            try:
                await _drain_user(factory, api_client, user_id, row_ids, now)
            except Exception:
                # 사용자별 격리 경계 — 행은 남아 다음 분에 다시 한다.
                _log.exception("calendar.delete_event.user_failed", user_id=user_id)

    await asyncio.gather(*(one(u, ids) for u, ids in by_user.items()))


@celery_app.task(name="worker.drain_calendar_deletes")
async def drain_calendar_deletes_task() -> None:
    api_client = GoogleCalendarApiClient(get_settings().google_calendar)
    try:
        await drain(get_worker_session_factory(), api_client, datetime.now(UTC))
    finally:
        await api_client.close()
