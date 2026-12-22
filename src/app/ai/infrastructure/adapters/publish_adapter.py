"""AI 포트 → 회고를 GitHub 로. POST /github/retrospectives/push 와 같은 유스케이스."""

from typing import Any

from app.github.application.dtos.commands import PushRetrospectiveCommand
from app.github.application.use_cases.push_retrospective import PushRetrospectiveUseCase
from app.github.domain.repositories.repository import IGitHubRepositoryRepository
from app.github.domain.utils.period_mapping import entry_to_period
from app.retrospective.domain.exceptions.exceptions import JournalEntryNotFoundException
from app.retrospective.domain.repositories.repository import IJournalEntryRepository
from app.settings.domain.repositories.repository import IUserSettingsRepository


class PublishAdapter:
    def __init__(
        self,
        push_uc: PushRetrospectiveUseCase,
        entry_repo: IJournalEntryRepository,
        settings_repo: IUserSettingsRepository,
        repository_repo: IGitHubRepositoryRepository,
    ) -> None:
        self._push = push_uc
        self._entries = entry_repo
        self._settings = settings_repo
        self._repositories = repository_repo

    async def target(self, user_id: str) -> dict[str, Any] | None:
        settings = await self._settings.find_by_user_id(user_id)
        if settings is None or settings.github_push_target_repository_id is None:
            return None
        found = await self._repositories.find_by_id(
            settings.github_push_target_repository_id, user_id
        )
        return {"repository": found.full_name, "private": found.is_private} if found else None

    async def push(self, user_id: str, entry_id: str) -> dict[str, Any]:
        entry = await self._entries.find_by_id(entry_id, user_id)
        if entry is None:
            raise JournalEntryNotFoundException()
        period_type, period_key = entry_to_period(entry)
        outcome = await self._push.execute(
            PushRetrospectiveCommand(
                user_id=user_id,
                period_type=period_type,
                period_key=period_key,
                content_markdown=entry.content,
            )
        )
        return {"html_url": outcome.html_url, "commit_sha": outcome.commit_sha}
