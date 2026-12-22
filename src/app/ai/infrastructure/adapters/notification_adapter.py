"""AI 포트 → 알림 읽기."""

from typing import Any

from app.notification.domain.repositories.repository import INotificationRepository


class NotificationAdapter:
    def __init__(self, repo: INotificationRepository) -> None:
        self._repo = repo

    async def recent(self, user_id: str, limit: int, unread_only: bool) -> list[dict[str, Any]]:
        rows = await self._repo.find_by_user_id(user_id, unread_only=unread_only)
        return [
            {
                "title": n.title,
                "message": n.message,
                "category": n.category.value,
                "read": n.is_read,
                "at": n.created_at,
            }
            for n in rows[:limit]
        ]
