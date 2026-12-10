"""할 일 출처(todos.external_origin) — AI 프롬프트 주입 방어용

Google 에서 가져온 할 일이 내가 만든 일정인지(google), 다른 사람이 만든 초대·공유 일정인지
(google_invite) 남긴다. 앱에서 만든 할 일은 NULL. 이미 가져온 행은 주최자를 알 수 없어 채우지
않는다(다음에 새로 가져오는 일정부터).

Revision ID: 050
Revises: 049
Create Date: 2026-12-10
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "050"
down_revision: Union[str, None] = "049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("todos", sa.Column("external_origin", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("todos", "external_origin")
