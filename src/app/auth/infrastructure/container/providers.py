from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.domain.repositories.token_revocation import ITokenRevocationRepository
from app.auth.infrastructure.persistence.repositories.token_revocation_repo import (
    TokenRevocationRepository,
)


class AuthProvider(Provider):
    """인증 모듈 — 예전부터 있던 auth 리포지터리·유스케이스는 아직 SharedProvider 쪽에 있다."""

    scope = Scope.REQUEST

    @provide
    def token_revocation_repo(self, session: AsyncSession) -> ITokenRevocationRepository:
        return TokenRevocationRepository(session)
