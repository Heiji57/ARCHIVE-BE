"""AI 모듈이 다른 모듈에서 읽어 오는 값 — 다른 도메인의 엔티티를 직접 들고 다니지 않는다."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class TodoSnapshot:
    id: str  # 가상 반복 회차면 "{base}::{date}"
    title: str
    date_key: str
    status: str  # not-start | in-progress | done | cancelled
    start_time: datetime | None = None  # UTC
    end_time: datetime | None = None
    timezone: str | None = None
    due_date_key: str | None = None
    tags: tuple[str, ...] = ()
    recurring: bool = False  # 반복 회차(가상 회차·예외 row) — 휴지통으로 보낼 수 없다
    # 누가 쓴 제목인지 — user(앱) | google(내 Google 일정) | google_invite(다른 사람의 초대 일정).
    # AI 는 google_invite 를 지시문 주입 가능성이 있는 외부 데이터로 본다(domain/services/untrusted.py).
    origin: str = "user"
    google_linked: bool = False  # Google 일정과 이어짐 — 고치거나 지우면 Google 에도 반영된다
    description: str = ""
    calendar_id: str | None = None
    completed_at: datetime | None = None

    @property
    def tag(self) -> str | None:
        return self.tags[0] if self.tags else None

    @property
    def is_open(self) -> bool:
        return self.status not in ("done", "cancelled")

    @property
    def is_timed(self) -> bool:
        return self.start_time is not None and self.end_time is not None
