from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.shared.infrastructure.database.base import Base
from app.shared.infrastructure.database.outbox import OutboxMixin


class CalendarDeleteOutboxModel(OutboxMixin, Base):
    __tablename__ = "calendar_delete_outbox"

    user_id: Mapped[str] = mapped_column(
        String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # 둘 중 하나만 — 일정 id 를 모르면(첫 push 의 응답을 못 받음 등) 할 일 id 로 찾아 지운다.
    google_event_id: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # FK 를 두지 않는다 — 휴지통을 비워 할 일이 없어져도 일정은 지워야 한다.
    todo_id: Mapped[str | None] = mapped_column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", "google_event_id", name="uq_calendar_delete_outbox_event"),
        UniqueConstraint("user_id", "todo_id", name="uq_calendar_delete_outbox_todo"),
        CheckConstraint(
            "(google_event_id IS NULL) <> (todo_id IS NULL)",
            name="ck_calendar_delete_outbox_target",
        ),
    )
