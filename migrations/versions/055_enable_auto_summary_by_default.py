"""자동 정리(주간·월간·연간) 기본값을 켠다 — 새로 가입한 사람만.

기존 행은 UPDATE 하지 않는다(직접 끈 것인지 원래 꺼져 있던 것인지 알 수 없다). 설정 행이 아직
없는 기존 사용자는 도메인 기본값을 따라 켜진 것으로 바뀌므로, 세 값이 꺼진 행을 먼저 만들어 준다.

downgrade 는 server_default 만 되돌린다 — 만들어 준 행은 사용자가 그 뒤 고쳤을 수 있어 남긴다.

Revision ID: 055
Revises: 054
Create Date: 2026-12-29
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "055"
down_revision: str | None = "054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("auto_summary_weekly", "auto_summary_monthly", "auto_summary_yearly")


def upgrade() -> None:
    op.execute(
        "INSERT INTO user_settings "
        "(user_id, auto_summary_weekly, auto_summary_monthly, auto_summary_yearly) "
        "SELECT u.id, false, false, false FROM users u "
        "WHERE NOT EXISTS (SELECT 1 FROM user_settings s WHERE s.user_id = u.id)"
    )
    for name in _COLUMNS:
        op.alter_column("user_settings", name, server_default=sa.text("true"))


def downgrade() -> None:
    for name in _COLUMNS:
        op.alter_column("user_settings", name, server_default=sa.text("false"))
