"""outbox — Google 일정 삭제, 계정 삭제 뒤 외부 토큰 철회

DB 변경과 같은 트랜잭션에 적고 워커가 커밋된 행만 실행한다(성공하면 행 삭제).

Revision ID: 054
Revises: 053
Create Date: 2026-12-29
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "054"
down_revision: str | None = "053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _common() -> list[sa.Column]:
    now = sa.text("now()")
    return [
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=now
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
    ]


def upgrade() -> None:
    op.create_table(
        "calendar_delete_outbox",
        *_common(),
        sa.Column("google_event_id", sa.String(1024), nullable=True),
        sa.Column("todo_id", sa.String(), nullable=True),
        sa.UniqueConstraint(
            "user_id", "google_event_id", name="uq_calendar_delete_outbox_event"
        ),
        sa.UniqueConstraint("user_id", "todo_id", name="uq_calendar_delete_outbox_todo"),
        sa.CheckConstraint(
            "(google_event_id IS NULL) <> (todo_id IS NULL)",
            name="ck_calendar_delete_outbox_target",
        ),
    )
    op.create_index(
        "ix_calendar_delete_outbox_next_attempt_at", "calendar_delete_outbox", ["next_attempt_at"]
    )
    op.create_table(
        "token_revocation_outbox",
        *_common(),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("provider_user_id", sa.String(), nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_token_revocation_outbox_next_attempt_at", "token_revocation_outbox", ["next_attempt_at"]
    )


def downgrade() -> None:
    op.drop_table("token_revocation_outbox")
    op.drop_table("calendar_delete_outbox")
