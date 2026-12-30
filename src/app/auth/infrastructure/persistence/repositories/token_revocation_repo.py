from sqlalchemy import and_, delete, exists, insert, or_

from app.auth.domain.repositories.token_revocation import ITokenRevocationRepository
from app.auth.infrastructure.persistence.models.oauth_connection_model import OAuthConnectionModel
from app.auth.infrastructure.persistence.models.token_revocation_model import TokenRevocationModel
from app.google_calendar.infrastructure.persistence.models.calendar_connection_model import (
    GoogleCalendarConnectionModel,
)
from app.shared.domain.utils.id import generate_id
from app.shared.infrastructure.database.outbox import OutboxRepository


class TokenRevocationRepository(
    OutboxRepository[TokenRevocationModel], ITokenRevocationRepository
):
    model = TokenRevocationModel

    async def add(
        self, user_id: str, provider: str, provider_user_id: str, token: str
    ) -> None:
        await self._session.execute(
            insert(TokenRevocationModel).values(
                id=generate_id("trev"),
                user_id=user_id,
                provider=provider,
                provider_user_id=provider_user_id,
                token=token,
            )
        )

    async def drop_reconnected(self) -> None:
        """같은 외부 계정을 새 계정이 다시 연결했으면 철회하지 않는다 — 철회는 토큰 하나가 아니라
        그 외부 계정의 앱 권한 전체라, 방금 연결한 로그인·캘린더까지 끊긴다."""
        row = TokenRevocationModel
        login = OAuthConnectionModel
        calendar = GoogleCalendarConnectionModel
        await self._session.execute(
            delete(row)
            .where(
                or_(
                    exists().where(
                        login.provider == row.provider,
                        login.provider_user_id == row.provider_user_id,
                    ),
                    and_(
                        row.provider == "google",
                        exists().where(calendar.google_user_id == row.provider_user_id),
                    ),
                )
            )
            .execution_options(synchronize_session=False)
        )
