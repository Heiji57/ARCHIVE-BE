"""캘린더 동기화를 처음부터 다시 — 반복 일정을 펼치지 않는 조회로 바꿔서

events.list 를 반복 원본 단위(singleEvents 없음)로 바꿨다. syncToken 은 처음 조회와 같은
매개변수로만 이어 쓸 수 있으니 기존 토큰을 비워 다음 동기화가 기간 전체를 다시 받게 한다.
이미 가져온 할 일은 google_event_id 로 중복 없이 건너뛴다. 되돌릴 것 없음(데이터만).

Revision ID: 051
Revises: 050
Create Date: 2026-12-17
"""
from typing import Sequence, Union

from alembic import op

revision: str = "051"
down_revision: Union[str, None] = "050"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE google_calendar_connections SET sync_token = NULL")


def downgrade() -> None:
    # 토큰이 없으면 다음 동기화가 다시 받는다 — 되돌릴 필요 없음.
    pass
