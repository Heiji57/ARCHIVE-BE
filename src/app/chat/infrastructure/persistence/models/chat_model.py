from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infrastructure.database.base import Base


class ChatConnectionModel(Base):
    __tablename__ = "chat_connections"
    __table_args__ = (
        UniqueConstraint("user_id", "provider", name="uq_chat_connections_user"),
        UniqueConstraint("provider", "external_user_id", name="uq_chat_connections_external"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(16))
    external_user_id: Mapped[str] = mapped_column(String(64))
    account_name: Mapped[str | None] = mapped_column(String(100))
    dm_channel_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    schedule_enabled: Mapped[bool] = mapped_column(Boolean)
    lead_minutes: Mapped[int] = mapped_column(Integer)
    free_slot_enabled: Mapped[bool] = mapped_column(Boolean)
    retro_enabled: Mapped[bool] = mapped_column(Boolean)
    retro_at: Mapped[str] = mapped_column(String(5))
    retro_sent_date: Mapped[date | None] = mapped_column(Date)
    free_day: Mapped[date | None] = mapped_column(Date)
    free_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    free_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    free_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatDeliveryModel(Base):
    __tablename__ = "chat_deliveries"
    __table_args__ = (
        Index("ix_chat_deliveries_connection", "connection_id"),
        Index(
            "ix_chat_deliveries_pending",
            "created_at",
            postgresql_where=text("state = 'pending'"),
        ),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    connection_id: Mapped[str] = mapped_column(
        String, ForeignKey("chat_connections.id", ondelete="CASCADE")
    )
    user_id: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16))
    message_id: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    handled_interaction_ids: Mapped[list[str]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatReminderClaimModel(Base):
    __tablename__ = "chat_reminder_claims"

    connection_id: Mapped[str] = mapped_column(
        String, ForeignKey("chat_connections.id", ondelete="CASCADE"), primary_key=True
    )
    todo_key: Mapped[str] = mapped_column(String, primary_key=True)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
