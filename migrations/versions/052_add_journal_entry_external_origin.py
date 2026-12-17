"""회고 출처(journal_entries.external_origin) — AI 프롬프트 주입 방어용

다른 사람이 쓸 수 있는 데이터(커밋·초대 일정)를 읽은 AI 차례의 회고 초안을 적용해 만든 회고에
`ai_tainted` 를 남긴다. 이후 차례가 그 회고를 '사용자가 쓴 글' 로 읽지 않게(세탁 방지). 사용자가
쓴 회고와 이미 있는 행은 NULL(= user).

Revision ID: 052
Revises: 051
Create Date: 2026-12-17
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "052"
down_revision: Union[str, None] = "051"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("journal_entries", sa.Column("external_origin", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("journal_entries", "external_origin")
