from abc import ABC, abstractmethod
from datetime import date

from app.settings.domain.models.user_settings import UserSettings


class IUserSettingsRepository(ABC):
    @abstractmethod
    async def find_by_user_id(self, user_id: str) -> UserSettings | None: ...

    @abstractmethod
    async def save(self, settings: UserSettings) -> UserSettings: ...

    @abstractmethod
    async def claim_sent(self, user_id: str, field: str, day: date) -> bool:
        """예약 알림·주간 이메일의 그날 발송을 선점한다 — 발송일 컬럼만 원자적으로 갱신.

        `field` 는 `last_due_reminder_date` / `last_day_end_reminder_date` /
        `last_weekly_email_date`. 아직 `day` 가 아니면 `day` 로 바꾸고 True, 이미 `day` 면
        False — 작업이 겹쳐 돌아도(행 잠금으로 직렬화) 한 번만 True 다. 행 전체를 쓰지 않아
        워커가 읽은 뒤 사용자가 PATCH 로 바꾼 다른 설정을 덮지 않는다.
        """
        ...

    @abstractmethod
    async def release_sent(
        self, user_id: str, field: str, day: date, previous: date | None
    ) -> None:
        """`claim_sent` 되돌리기 — 못 보냈을 때 다음 beat 가 다시 시도하게(아직 `day` 일 때만)."""
        ...
