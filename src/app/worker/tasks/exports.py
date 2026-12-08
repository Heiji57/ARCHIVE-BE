"""내보내기(12 §2).

- `worker.build_export`: zip 을 만들고 상태를 ready 로, 완료 알림
  (category: system, 링크 {kind: export, id}).
  실패하면 failed — 사용자가 다시 요청한다(자동 재시도 없음).
- `worker.purge_exports`(하루): 보관 7일이 지난 파일을 지운다(행은 남겨 GET 이 410).
"""

import json
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from redis.asyncio import Redis

from app.data.application.ports import ExportStorage
from app.data.domain.models.export import EXPORT_FILE_RETENTION
from app.data.infrastructure.export.builder import build_export
from app.data.infrastructure.export.storage import make_export_storage
from app.data.infrastructure.persistence.repositories.export_repo import ExportRepository
from app.notification.application.services.notifier import (
    STREAM_CHANNEL,
    Notifier,
    should_push_now,
    stream_payload,
)
from app.notification.domain.models.value_objects import NotificationCategory, NotificationType
from app.notification.infrastructure.persistence.repositories.notification_repo import (
    NotificationRepository,
)
from app.settings.infrastructure.persistence.repositories.user_settings_repo import (
    UserSettingsRepository,
)
from app.shared.domain.exceptions.external import StorageUnavailableException
from app.shared.infrastructure.config.settings import get_settings
from app.user.infrastructure.persistence.repositories.user_repo import UserRepository
from app.worker.celery_app import celery_app
from app.worker.db import get_worker_session_factory

_log = structlog.get_logger(__name__)

_DONE_TEXT = {
    "ko": ("내보내기", "내보내기 파일이 준비됐어요. 7일 동안 내려받을 수 있어요"),
    "en": ("Export", "Your export is ready. You can download it for 7 days"),
}


# BackgroundTasks 는 이 스택(dishka 미들웨어)에서 요청 세션 커밋보다 먼저 돈다 — 워커가 아직
# 커밋 안 된 행을 읽을 수 있으므로, 안 보이면 잠시 뒤 다시(요약 워커와 같은 방식, AsyncContextTask).
_VISIBILITY_RETRIES = 5


@celery_app.task(name="worker.build_export", bind=True, max_retries=_VISIBILITY_RETRIES)
async def build_export_task(self: Any, export_id: str) -> None:
    factory = get_worker_session_factory()
    async with factory.begin() as session:
        job = await ExportRepository(session).get(export_id)
    if job is None:
        if self.request.retries < _VISIBILITY_RETRIES:
            raise self.retry(countdown=1)
        # 끝까지 안 보이면 요청이 롤백된 것 — 만들 것이 없다.
        _log.warning("export.row_not_visible", export_id=export_id)
        return
    if job.status != "pending":
        return
    structlog.contextvars.bind_contextvars(user_id=job.user_id)
    if job.is_stuck(datetime.now(UTC)):
        # 큐가 밀려 1시간 넘게 기다렸다 — 조회는 이미 failed 로 보여 줬다(FE 가 실패로 끝냈을 수
        # 있다). 뒤늦게 ready 로 바뀌지 않게 failed 로 닫는다.
        _log.warning("export.stuck_before_build", export_id=export_id)
        async with factory.begin() as session:
            await ExportRepository(session).save(replace(job, status="failed"))
        return
    key = f"{job.id}.zip"
    storage: ExportStorage | None = None
    try:
        # 저장소도 안에서 만든다 — 만들다 실패해도(잘못된 접속 정보) pending 으로 남지 않게.
        storage = make_export_storage(get_settings())
        # 임시 디렉토리에 다 만든 뒤 저장소로 넘긴다 — 반쯤 만든 파일이 저장소에 보이지 않게.
        with tempfile.TemporaryDirectory(prefix="export-") as tmp:
            target = Path(tmp) / key
            async with factory.begin() as session:
                await build_export(session, job, target)
            await storage.save(key, target)
        now = datetime.now(UTC)
        ready = replace(
            job, status="ready", file_key=key, ready_at=now, expires_at=now + EXPORT_FILE_RETENTION
        )
        async with factory.begin() as session:
            repo = ExportRepository(session)
            # 만드는 사이 새 요청이 멈춘 작업으로 닫았거나(failed) 1시간을 넘겼으면 ready 로 덮지
            # 않는다 — 조회가 이미 failed 로 보여 준 작업이 뒤늦게 ready 가 되지 않게.
            current = await repo.get(job.id)
            late = current is None or current.status != "pending" or current.is_stuck(now)
            # 같은 작업이 두 번 돌아 먼저 끝난 쪽이 ready 로 만들었으면 그 파일(같은 키)은 지우지
            # 않는다 — 지우면 ready 행이 없는 파일을 가리킨다.
            keep_file = current is not None and current.status == "ready"
            if late:
                if current is not None and current.status == "pending":
                    await repo.save(replace(current, status="failed"))
            else:
                await repo.save(ready)
    except Exception:
        # 태스크 최상위 경계 — failed 로 닫는다(pending 으로 남으면 새 요청을 막는다). 올린 뒤
        # ready 저장이 실패했으면 파일을 가리키는 행이 없어 정리되지 않으니 여기서 지운다.
        _log.exception("export.build_failed", export_id=export_id)
        if storage is not None:
            await _discard(storage, key)
        async with factory.begin() as session:
            await ExportRepository(session).save(replace(job, status="failed"))
        return
    if late:
        _log.warning("export.finished_too_late", export_id=export_id)
        if not keep_file:
            await _discard(storage, key)
        return
    try:
        await _notify_ready(job.user_id, job.id)
    except Exception:
        # 알림 실패가 이미 끝난 내보내기를 되돌리지 않게 — 기록만(FE 는 GET 으로 상태를 본다).
        _log.exception("export.notify_failed", export_id=export_id)


async def _discard(storage: ExportStorage, key: str) -> None:
    try:
        await storage.remove(key)  # 올리기 전이면 없는 키 — 오류 아님
    except StorageUnavailableException:
        # 지우지 못한 파일은 가리키는 행이 없다 — 객체 저장소는 버킷 수명 규칙이 지운다.
        _log.warning("export.discard_failed", key=key, exc_info=True)


async def _notify_ready(user_id: str, export_id: str) -> None:
    settings = get_settings()
    async with get_worker_session_factory().begin() as session:
        settings_repo = UserSettingsRepository(session)
        user_settings = await settings_repo.find_by_user_id(user_id)
        locale = (user_settings.locale if user_settings else None) or "ko"
        title, message = _DONE_TEXT["ko" if locale.startswith("ko") else "en"]
        notification = await Notifier(
            NotificationRepository(session), settings_repo, UserRepository(session)
        ).notify(
            user_id,
            type=NotificationType.SUCCESS,
            category=NotificationCategory.SYSTEM,
            title=title,
            message=message,
            link={"kind": "export", "id": export_id},
            settings=user_settings,
        )
    if notification is not None and should_push_now(notification):
        redis = Redis.from_url(settings.redis.cache_url, decode_responses=True)
        try:
            await redis.publish(
                STREAM_CHANNEL.format(user_id=user_id),
                json.dumps(stream_payload(notification)),
            )
        finally:
            await redis.aclose()


@celery_app.task(name="worker.purge_exports")
async def purge_exports_task() -> None:
    storage = make_export_storage(get_settings())
    factory = get_worker_session_factory()
    async with factory.begin() as session:
        expired = await ExportRepository(session).find_files_expired(datetime.now(UTC))
    # 파일 삭제(네트워크)는 트랜잭션 밖에서 — 저장소가 느려도 DB 연결·행 잠금을 오래 쥐지 않게.
    for job in expired:
        if job.file_key:
            try:
                await storage.remove(job.file_key)
            except StorageUnavailableException:
                # file_key 를 남겨 내일 다시 — 한 파일 때문에 나머지 정리가 멈추지 않게.
                _log.warning("export.purge_failed", export_id=job.id, exc_info=True)
                continue
        async with factory.begin() as session:
            await ExportRepository(session).save(replace(job, file_key=None))
