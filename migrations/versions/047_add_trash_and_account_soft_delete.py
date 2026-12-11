"""휴지통(todos·journal_entries.deleted_at)과 계정 soft delete(users.deleted_at), 프로필 이름·사진

- deleted_at 이 채워진 행은 모든 ORM 조회에서 빠진다(shared/infrastructure/database/soft_delete.py).
- 유일 조건은 지우지 않은 행끼리만 — 휴지통의 회고가 같은 날 새 회고를, 지운 계정의 이메일이
  새 가입을 막지 않게 부분 유니크 인덱스로 바꾼다.

Revision ID: 047
Revises: 046
Create Date: 2026-11-16
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import context, op

revision: str = "047"
down_revision: Union[str, None] = "046"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for table in ("todos", "journal_entries"):
        op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        op.create_index(f"ix_{table}_user_deleted", table, ["user_id", "deleted_at"])

    op.drop_constraint("uq_journal_entries_user_date_retro_type", "journal_entries", type_="unique")
    op.create_index(
        "uq_journal_entries_user_date_retro_type",
        "journal_entries",
        ["user_id", "date_key", "retro_type"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.add_column("users", sa.Column("display_name", sa.String(50), nullable=True))
    op.add_column("users", sa.Column("avatar_key", sa.String(100), nullable=True))
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint("users_email_key", "users", type_="unique")
    op.create_index(
        "uq_users_email_active",
        "users",
        ["email"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )


# 내릴 때 휴지통·지운 계정 행을 영구 삭제해도 된다는 명시적 동의: alembic -x purge_soft_deleted=true
_PURGE_FLAG = "purge_soft_deleted"
_SOFT_DELETE_TABLES = ("users", "todos", "journal_entries")
# users FK(CASCADE)가 없는 사용자 소유 테이블(user/infrastructure/persistence/account_purge.py
# _UNLINKED 와 같은 목록 — 이 리비전 시점 기준).
_UNLINKED_USER_TABLES = (
    "topic_entry_chunks",
    "topic_todo_embeddings",
    "topic_embedding_queue",
    "topic_digests",
    "topics",
)


def _purge_soft_deleted(bind: sa.engine.Connection) -> None:
    """휴지통 할 일·회고와 지운 계정을 영구 삭제 — 30일 뒤 purge 작업이 할 일을 앞당긴다."""
    deleted_users = "SELECT id FROM users WHERE deleted_at IS NOT NULL"
    for table in _UNLINKED_USER_TABLES:
        bind.execute(sa.text(f"DELETE FROM {table} WHERE user_id IN ({deleted_users})"))
    bind.execute(sa.text("DELETE FROM users WHERE deleted_at IS NOT NULL"))  # 나머지는 CASCADE

    # 청크·임베딩은 FK 가 없어 따로 지운다(휴지통 영구 삭제와 같음).
    trashed_todos = "SELECT id FROM todos WHERE deleted_at IS NOT NULL"
    trashed_entries = "SELECT id FROM journal_entries WHERE deleted_at IS NOT NULL"
    bind.execute(sa.text(f"DELETE FROM topic_todo_embeddings WHERE todo_id IN ({trashed_todos})"))
    bind.execute(sa.text(f"DELETE FROM topic_entry_chunks WHERE entry_id IN ({trashed_entries})"))
    bind.execute(
        sa.text(
            "DELETE FROM topic_embedding_queue WHERE"
            f" (entity_type = 'todo' AND entity_id IN ({trashed_todos}))"
            f" OR (entity_type = 'entry' AND entity_id IN ({trashed_entries}))"
        )
    )
    bind.execute(sa.text("DELETE FROM todos WHERE deleted_at IS NOT NULL"))
    bind.execute(sa.text("DELETE FROM journal_entries WHERE deleted_at IS NOT NULL"))


def downgrade() -> None:
    # deleted_at 을 그냥 지우면 휴지통 행과 지운 계정이 되살아나고(지운 계정으로 다시 로그인),
    # 전체 유니크 제약 복원이 휴지통·새 행의 같은 날 회고 / 지운 계정·새 가입의 같은 이메일로
    # 실패한다.
    # 그래서 soft delete 된 행이 있으면 기본은 멈추고, 동의(-x purge_soft_deleted=true)가 있으면
    # 영구 삭제한 뒤 내린다.
    bind = op.get_bind()
    counts = {
        table: bind.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE deleted_at IS NOT NULL")
        ).scalar_one()
        for table in _SOFT_DELETE_TABLES
    }
    if any(counts.values()):
        if context.get_x_argument(as_dictionary=True).get(_PURGE_FLAG) != "true":
            raise RuntimeError(
                f"047 downgrade 중단 — soft delete 된 행이 있다 {counts}. deleted_at 을 지우면 "
                "휴지통 행·지운 계정이 되살아나고 유니크 제약 복원이 실패한다. 이 행들을 영구 "
                f"삭제하고 내리려면: alembic -x {_PURGE_FLAG}=true downgrade 046"
            )
        _purge_soft_deleted(bind)

    op.drop_index("uq_users_email_active", table_name="users")
    op.create_unique_constraint("users_email_key", "users", ["email"])
    for col in ("deleted_at", "avatar_key", "display_name"):
        op.drop_column("users", col)
    op.drop_index("uq_journal_entries_user_date_retro_type", table_name="journal_entries")
    op.create_unique_constraint(
        "uq_journal_entries_user_date_retro_type",
        "journal_entries",
        ["user_id", "date_key", "retro_type"],
    )
    for table in ("journal_entries", "todos"):
        op.drop_index(f"ix_{table}_user_deleted", table_name=table)
        op.drop_column(table, "deleted_at")
