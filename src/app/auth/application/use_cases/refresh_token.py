"""Refresh token 회전 + reuse detection.

SessionService.rotate() 가 정책의 본체. 본 use case 는 라우터 응답 형태로 어댑트만 한다.

응답 시 refresh_token 이 빈 문자열이면 grace window hit — 호출자는 기존 RT 쿠키를
**갱신하지 않고 그대로** 두면 된다 (라우터에서 분기).

`user` 는 지운 계정 확인에서 이미 읽은 사용자다 — 응답에 `/auth/me` 와 같은 사용자 객체를 실어
FE 가 첫 화면에서 `/auth/me` 왕복을 건너뛰게 한다(추가 조회 없음).
"""
from typing import TypedDict

from app.auth.application.services.session_service import (
    RequestMeta,
    SessionService,
)
from app.auth.domain.exceptions.exceptions import RefreshTokenInvalidException
from app.shared.infrastructure.auth.jwt import create_access_token
from app.user.domain.models.user import User
from app.user.domain.repositories.repository import IUserRepository


class RefreshResult(TypedDict):
    access_token: str
    refresh_token: str  # "" 면 grace hit
    user: User


class RefreshTokenUseCase:
    def __init__(self, session_service: SessionService, user_repo: IUserRepository) -> None:
        self._session_service = session_service
        self._user_repo = user_repo

    async def execute(
        self,
        raw_refresh_token: str,
        device_info: str | None,
        ip: str | None = None,
    ) -> RefreshResult:
        rotated = await self._session_service.rotate(
            raw_refresh_token, RequestMeta(user_agent=device_info, ip=ip)
        )
        # 지운 계정의 세션이 남아 있어도(마무리 작업의 세션 폐기가 늦거나 실패한 경우) 새 토큰을 주지 않는다.
        user = await self._user_repo.find_by_id(rotated.user_id)
        if user is None:
            await self._session_service.revoke(rotated.session_id, rotated.user_id)
            raise RefreshTokenInvalidException()
        return {
            "access_token": create_access_token(rotated.user_id, auth_time=rotated.issued_at),
            "refresh_token": rotated.refresh_token,  # "" 면 grace hit
            "user": user,
        }
