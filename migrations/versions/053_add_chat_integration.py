"""메신저(Discord) 연동 — 연결, 보낸 메시지(버튼 처리), 일정 알림 선점

chat_connections 는 (user_id, provider)·(provider, external_user_id) 가 각각 유일.
계정·연결을 지우면 배달·선점 기록도 같이 지워진다(FK cascade).

Revision ID: 053
Revises: 052
Create Date: 2026-12-28
"""
from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "053"
down_revision: str | None = "052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _ts(name: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "chat_connections",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("external_user_id", sa.String(64), nullable=False),
        sa.Column("account_name", sa.String(100), nullable=True),
        sa.Column("dm_channel_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("schedule_enabled", sa.Boolean(), nullable=False),
        sa.Column("lead_minutes", sa.Integer(), nullable=False),
        sa.Column("free_slot_enabled", sa.Boolean(), nullable=False),
        sa.Column("retro_enabled", sa.Boolean(), nullable=False),
        sa.Column("retro_at", sa.String(5), nullable=False),
        sa.Column("retro_sent_date", sa.Date(), nullable=True),
        sa.Column("free_day", sa.Date(), nullable=True),
        sa.Column("free_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        _ts("free_sent_at"),
        _ts("free_checked_at"),
        _ts("last_sent_at"),
        _ts("created_at", nullable=False),
        _ts("updated_at"),
        sa.UniqueConstraint("user_id", "provider", name="uq_chat_connections_user"),
        sa.UniqueConstraint(
            "provider", "external_user_id", name="uq_chat_connections_external"
        ),
    )
    op.create_table(
        "chat_deliveries",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "connection_id",
            sa.String(),
            sa.ForeignKey("chat_connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("message_id", sa.String(64), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("handled_interaction_ids", postgresql.JSONB(), nullable=False),
        _ts("created_at", nullable=False),
        _ts("updated_at"),
    )
    op.create_index("ix_chat_deliveries_connection", "chat_deliveries", ["connection_id"])
    op.create_index(
        "ix_chat_deliveries_pending",
        "chat_deliveries",
        ["created_at"],
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_table(
        "chat_reminder_claims",
        sa.Column(
            "connection_id",
            sa.String(),
            sa.ForeignKey("chat_connections.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("todo_key", sa.String(), primary_key=True),
        sa.Column("start_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("chat_reminder_claims")
    op.drop_index("ix_chat_deliveries_pending", table_name="chat_deliveries")
    op.drop_index("ix_chat_deliveries_connection", table_name="chat_deliveries")
    op.drop_table("chat_deliveries")
    op.drop_table("chat_connections")
