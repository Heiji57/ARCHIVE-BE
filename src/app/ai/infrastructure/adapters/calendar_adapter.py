"""AI 포트 → 사용자 캘린더 읽기."""

from typing import Any

from app.calendars.domain.repositories.repository import ICalendarRepository


class CalendarAdapter:
    def __init__(self, repo: ICalendarRepository) -> None:
        self._repo = repo

    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        return [
            {
                "id": c.id,
                "name": c.name,
                "default": c.is_default,
                "push_to_google": c.push_to_google,
            }
            for c in await self._repo.list_by_user(user_id)
        ]
