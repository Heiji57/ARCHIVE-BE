from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infrastructure.database.base import Base
from app.shared.infrastructure.database.outbox import OutboxMixin


class TokenRevocationModel(OutboxMixin, Base):
    """철회가 끝나거나 24시간이 지나면 행(토큰)을 지운다. 토큰은 로그에 남기지 않는다."""

    __tablename__ = "token_revocation_outbox"

    user_id: Mapped[str] = mapped_column(
        String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_user_id: Mapped[str] = mapped_column(String, nullable=False)
    token: Mapped[str] = mapped_column(Text, nullable=False)
