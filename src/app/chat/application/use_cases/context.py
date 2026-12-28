"""사용자 언어·시간대·설정 — 메시지를 만들 때 공통으로 읽는다."""

from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.chat.application.texts import texts
from app.settings.domain.models.user_settings import UserSettings
from app.settings.domain.repositories.repository import IUserSettingsRepository
from app.user.domain.repositories.repository import IUserRepository


@dataclass(frozen=True)
class UserView:
    settings: UserSettings
    tz: ZoneInfo
    t: dict[str, str]


class UserViews:
    def __init__(self, settings_repo: IUserSettingsRepository, user_repo: IUserRepository) -> None:
        self._settings = settings_repo
        self._users = user_repo

    async def of(self, user_id: str) -> UserView:
        settings = await self._settings.find_by_user_id(user_id) or UserSettings.default(user_id)
        user = await self._users.find_by_id(user_id)
        try:
            tz = ZoneInfo(user.timezone if user else "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            tz = ZoneInfo("UTC")
        return UserView(settings, tz, texts(settings.locale))
