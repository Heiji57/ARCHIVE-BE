"""계정 삭제 뒤 작업(01 §3).

- `worker.finish_account_deletion`: users.deleted_at 커밋을 확인한 뒤 토큰 표식·세션 폐기·사진 파일
  삭제. 안 보이면 잠시 뒤 다시, 끝까지 안 보이면(롤백) 아무것도 안 한다.
- `worker.revoke_account_tokens`(1분): 계정 삭제 트랜잭션이 `token_revocation_outbox` 에 적어 둔
  GitHub·Google 토큰을 철회한다. 실패하면 간격을 늘려 다시, 24시간이 지나면 토큰을 지우고 포기한다
  (`worker/outbox.py`).
- `worker.purge_deleted_accounts`(하루): 지운 지 30일 지난 계정을 완전히 지운다. 아무도 가리키지
  않는 프로필 사진 파일도 정리한다.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import structlog
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.application.services.session_service import SessionService
from app.auth.application.use_cases.delete_account import FinishAccountDeletionUseCase
from app.auth.infrastructure.cache.auth_token import AuthTokenCache
from app.auth.infrastructure.external.account_deletion import RedisDeletedAccountMarker
from app.auth.infrastructure.persistence.models.token_revocation_model import TokenRevocationModel
from app.auth.infrastructure.persistence.repositories.token_revocation_repo import (
    TokenRevocationRepository,
)
from app.auth.infrastructure.storage.avatar_storage import (
    SweepableAvatarStorage,
    make_avatar_storage,
)
from app.data.infrastructure.export.storage import make_export_storage
from app.data.infrastructure.persistence.repositories.export_repo import ExportRepository
from app.shared.domain.exceptions.external import StorageUnavailableException
from app.shared.infrastructure.config.settings import AppConfig, get_settings
from app.user.infrastructure.persistence.account_purge import purge_unlinked_user_data
from app.user.infrastructure.persistence.repositories.user_repo import UserRepository
from app.worker.celery_app import celery_app
from app.worker.db import get_worker_session_factory
from app.worker.outbox import BATCH, run_one

_log = structlog.get_logger(__name__)

ACCOUNT_RETENTION = timedelta(days=30)
_TIMEOUT = httpx.Timeout(10.0)


async def _revoke(client: httpx.AsyncClient, provider: str, token: str) -> bool:
    settings = get_settings()
    if provider == "github":
        cfg = settings.github_oauth
        resp = await client.request(
            "DELETE",
            f"https://api.github.com/applications/{cfg.client_id}/grant",
            auth=(cfg.client_id, cfg.client_secret),
            json={"access_token": token},
            headers={"Accept": "application/vnd.github+json"},
        )
        return resp.status_code in (204, 404, 422)  # 404/422 = 이미 무효
    if provider == "google":
        resp = await client.post(
            "https://oauth2.googleapis.com/revoke",
            data={"token": token},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        return resp.status_code in (200, 400)  # 400 invalid_token = 이미 무효
    return True


_FINISH_RETRIES = 5
_ORPHAN_AVATAR_AGE_SECONDS = 86400  # 방금 올린(아직 커밋 전일 수 있는) 파일은 건드리지 않게


@celery_app.task(name="worker.finish_account_deletion", bind=True, max_retries=_FINISH_RETRIES)
async def finish_account_deletion_task(
    self: Any, user_id: str, avatar_key: str | None
) -> None:
    settings = get_settings()
    async with get_worker_session_factory().begin() as session:
        deleted = await UserRepository(session).is_deleted(user_id)
    redis = Redis.from_url(settings.redis.auth_url, decode_responses=True)
    try:
        if not deleted:
            # 요청 커밋보다 먼저 왔을 수 있다 — 잠시 뒤 다시(AsyncContextTask).
            if self.request.retries < _FINISH_RETRIES:
                raise self.retry(countdown=1)
            # 끝까지 안 보이면 요청이 롤백된 것 — 계정은 그대로이니 아무것도 하지 않는다.
            _log.warning("account.delete_not_committed", user_id=user_id)
            return
        await FinishAccountDeletionUseCase(
            SessionService(AuthTokenCache(redis, settings.auth), settings.auth),
            RedisDeletedAccountMarker(redis, settings.auth.access_token_expire_minutes * 60),
            _avatar_storage_or_none(settings, user_id),
        ).execute(user_id, avatar_key)
    finally:
        await redis.aclose()


def _avatar_storage_or_none(settings: AppConfig, user_id: str) -> SweepableAvatarStorage | None:
    # 사진 저장소를 만들지 못해도(잘못된 접속 정보) 토큰 표식·세션 폐기는 해야 한다.
    try:
        return make_avatar_storage(settings)
    except StorageUnavailableException:
        _log.warning("account.avatar_storage_unavailable", user_id=user_id, exc_info=True)
        return None


async def drain_revocations(
    factory: async_sessionmaker[AsyncSession], client: httpx.AsyncClient, now: datetime
) -> None:
    async def send(row: TokenRevocationModel) -> bool:
        try:
            ok = await _revoke(client, row.provider, row.token)
        except httpx.HTTPError as e:
            # 예외 메시지·traceback 은 남기지 않는다 — 토큰이 섞일 수 있다.
            _log.warning(
                "account.revoke_failed", provider=row.provider, error_type=type(e).__name__
            )
            return False
        if not ok:
            _log.warning("account.revoke_failed", provider=row.provider)
        return ok

    async with factory.begin() as session:
        due = await TokenRevocationRepository(session).find_due(now, BATCH)
    for row in due:
        # 한 줄마다 다시 본다 — 앞 줄을 철회하는 사이 다시 가입해 연결했을 수 있다.
        async with factory.begin() as session:
            await TokenRevocationRepository(session).drop_reconnected()
        await run_one(factory, TokenRevocationRepository, row.id, now, send)


@celery_app.task(name="worker.revoke_account_tokens")
async def revoke_account_tokens_task() -> None:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        await drain_revocations(get_worker_session_factory(), client, datetime.now(UTC))


@celery_app.task(name="worker.purge_deleted_accounts")
async def purge_deleted_accounts_task() -> None:
    settings = get_settings()
    storage = make_avatar_storage(settings)
    exports = make_export_storage(settings)
    before = datetime.now(UTC) - ACCOUNT_RETENTION
    factory = get_worker_session_factory()
    async with factory.begin() as session:
        users = await UserRepository(session).find_deleted_before(before)
    for user in users:
        try:
            # 파일 먼저 — 행을 지운 뒤 파일 삭제가 실패하면 가리키는 행이 없어 영영 남는다.
            # 파일 삭제가 실패하면 계정은 그대로 두고 내일 다시 한다(지우기는 몇 번 해도 같다).
            async with factory.begin() as session:
                export_files = await ExportRepository(session).file_keys_of(user.id)
            for key in export_files:
                await exports.remove(key)
            if user.avatar_key:
                await storage.remove(user.avatar_key)
            async with factory.begin() as session:
                await purge_unlinked_user_data(session, user.id)
                await UserRepository(session).purge(user.id)
            _log.info("account.purged", user_id=user.id)
        except Exception:
            # 계정별 격리 경계 — 한 계정의 실패가 다른 계정 정리를 막지 않게.
            _log.exception("account.purge_failed", user_id=user.id)

    # 아무도 가리키지 않는 사진 파일(바꾼·지운 사진의 옛 파일) 정리.
    async with factory.begin() as session:
        referenced = await UserRepository(session).avatar_keys()
    try:
        stale = await storage.stale_keys(_ORPHAN_AVATAR_AGE_SECONDS)
    except StorageUnavailableException:
        _log.warning("account.orphan_avatar_list_failed", exc_info=True)
        return
    for key in stale:
        if key in referenced:
            continue
        try:
            await storage.remove(key)
        except StorageUnavailableException:
            # 파일별 격리 — 한 파일 때문에 나머지 정리가 멈추지 않게(남은 것은 내일 다시).
            _log.warning("account.orphan_avatar_remove_failed", key=key, exc_info=True)
