"""계정 삭제 — soft delete(01 §3).

두 단계로 나눈다 — Redis·파일·외부 작업은 DB 커밋이 확인된 뒤에만(롤백되면 아무것도 바뀌지 않게).
1. `DeleteAccountUseCase`(요청 트랜잭션): users.deleted_at, OAuth·캘린더·메신저 연결 행 삭제
   (같은 GitHub·Google 계정으로 다시 가입할 수 있게), 프로필 사진 키 비우기, 철회할 외부 토큰을
   outbox 에 적기(`worker.revoke_account_tokens` 가 커밋된 것만 철회한다).
2. `FinishAccountDeletionUseCase`(작업 `worker.finish_account_deletion` — deleted_at 커밋을 확인한
   뒤): 남은 access token 표식, 모든 refresh 세션 폐기, 사진 파일 삭제.
   라우터 BackgroundTasks 는 이 스택에서 요청 커밋보다 먼저 돌 수 있어 직접 하지 않는다.
데이터는 30일 뒤 worker.purge_deleted_accounts 가 지운다.
"""

import time
from dataclasses import replace
from datetime import UTC, datetime

import structlog

from app.auth.application.ports import (
    AvatarStorage,
    DeletedAccount,
    DeletedAccountMarker,
)
from app.auth.application.services.session_service import SessionService
from app.auth.domain.exceptions.exceptions import (
    AccountDeleteConfirmMismatchException,
    ReauthRequiredException,
)
from app.auth.domain.repositories.repository import IOAuthConnectionRepository
from app.auth.domain.repositories.token_revocation import ITokenRevocationRepository
from app.chat.domain.repositories.repository import IChatRepository
from app.google_calendar.domain.repositories.repository import (
    IGoogleCalendarConnectionRepository,
)
from app.shared.domain.context.user_context import UserContext
from app.shared.domain.exceptions.external import StorageUnavailableException
from app.user.domain.exceptions.exceptions import UserNotFoundException
from app.user.domain.repositories.repository import IUserRepository

_log = structlog.get_logger(__name__)

REAUTH_WINDOW_SECONDS = 600


class DeleteAccountUseCase:
    def __init__(
        self,
        user_repo: IUserRepository,
        oauth_repo: IOAuthConnectionRepository,
        calendar_repo: IGoogleCalendarConnectionRepository,
        chat_repo: IChatRepository,
        revocations: ITokenRevocationRepository,
    ) -> None:
        self._user_repo = user_repo
        self._oauth_repo = oauth_repo
        self._calendar_repo = calendar_repo
        self._chat_repo = chat_repo
        self._revocations = revocations

    async def execute(
        self, current: UserContext, confirm: str, now: float | None = None
    ) -> DeletedAccount:
        now = now if now is not None else time.time()
        # "최근 로그인" = 자격 증명을 확인한 시각(auth_time). refresh 로는 갱신되지 않는다.
        if current.auth_time is None or now - current.auth_time > REAUTH_WINDOW_SECONDS:
            raise ReauthRequiredException()
        user = await self._user_repo.find_by_id(current.id)
        if user is None:
            raise UserNotFoundException()
        # 확인 값 = 표시 이름(그대로) 또는 이메일(대소문자 무시).
        given = confirm.strip()
        by_name = bool(user.display_name) and given == user.display_name
        by_email = given.lower() == str(user.email).lower()
        if not given or not (by_name or by_email):
            raise AccountDeleteConfirmMismatchException()

        for conn in await self._oauth_repo.find_by_user_id(user.id):
            await self._revocations.add(
                user.id, conn.provider.value, conn.provider_user_id, conn.access_token
            )
            await self._oauth_repo.delete(conn.id)
        calendar = await self._calendar_repo.find_by_user_id(user.id)
        if calendar is not None:
            await self._revocations.add(
                user.id, "google", calendar.google_user_id, calendar.refresh_token
            )
            await self._calendar_repo.delete_by_user_id(user.id)

        # 메신저 연결·보낸 메시지 기록 — 지운 뒤에는 알림도 버튼도 없어야 한다.
        await self._chat_repo.delete_all_for_user(user.id)

        if user.avatar_key:  # 공개 경로로 서빙되는 사진은 30일 기다리지 않고 바로 내린다
            await self._user_repo.save(replace(user, avatar_key=None, updated_at=datetime.now(UTC)))
        await self._user_repo.soft_delete(user.id)
        return DeletedAccount(user.id, user.avatar_key)


class FinishAccountDeletionUseCase:
    """deleted_at 커밋이 확인된 뒤(워커). 실패해도 계정은 이미 지워졌다 — 세션이 남아도 refresh 가
    사용자 조회로 지운 계정을 거절한다."""

    def __init__(
        self,
        session_service: SessionService,
        marker: DeletedAccountMarker,
        storage: AvatarStorage | None,
    ) -> None:
        """storage=None: 저장소를 만들지 못했다(워커) — 사진 파일은 고아 정리에 맡긴다."""
        self._sessions = session_service
        self._marker = marker
        self._storage = storage

    async def execute(self, user_id: str, avatar_key: str | None) -> None:
        await self._marker.mark(user_id)
        await self._sessions.revoke_all(user_id)
        if not avatar_key:
            return
        # 키는 이미 비웠으니 실패해도 아무도 안 가리키는 파일로 남고, 하루 한 번 고아 정리가 지운다.
        if self._storage is None:
            _log.warning("account.avatar_remove_skipped", user_id=user_id)
            return
        try:
            await self._storage.remove(avatar_key)
        except StorageUnavailableException:
            _log.warning("account.avatar_remove_failed", user_id=user_id, exc_info=True)
