"""AI 포트 → 회고 폴더. 이동은 PATCH /entries/{id}/folder 와 같은 규칙."""

from typing import Any

from app.retrospective.application.dtos.folder_commands import (
    CreateFolderCommand,
    MoveEntryToFolderCommand,
)
from app.retrospective.application.use_cases.create_folder import CreateFolderUseCase
from app.retrospective.application.use_cases.list_folders import ListFoldersUseCase
from app.retrospective.application.use_cases.move_entry_to_folder import MoveEntryToFolderUseCase
from app.retrospective.domain.models.value_objects import RetroType, SummaryType
from app.retrospective.domain.repositories.repository import (
    IFolderRepository,
    IJournalEntryRepository,
    IRetroSummaryRepository,
)


class FolderAdapter:
    def __init__(
        self,
        list_uc: ListFoldersUseCase,
        create_uc: CreateFolderUseCase,
        move_uc: MoveEntryToFolderUseCase,
        folder_repo: IFolderRepository,
        entry_repo: IJournalEntryRepository,
        summary_repo: IRetroSummaryRepository,
    ) -> None:
        self._list = list_uc
        self._create = create_uc
        self._move = move_uc
        self._folders = folder_repo
        self._entries = entry_repo
        self._summaries = summary_repo

    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        return [
            {"id": f.id, "name": f.name, "parent_id": f.parent_folder_id}
            for f in await self._list.execute(user_id)
        ]

    async def ensure(self, user_id: str, name: str) -> str:
        found = await self._folders.find_by_name(user_id, None, name)
        if found is None:
            found = await self._create.execute(CreateFolderCommand(user_id=user_id, name=name))
        return found.id

    async def locate(self, user_id: str, retro_type: str, retro_id: str) -> dict[str, Any] | None:
        if retro_type == RetroType.DAILY.value:
            entry = await self._entries.find_by_id(retro_id, user_id)
            if entry is None or entry.retro_type != RetroType.DAILY:
                return None
            return {"title": entry.title, "folder_id": entry.folder_id}
        summary = await self._summaries.find_by_id(retro_id, user_id)
        if summary is None or summary.summary_type.value != retro_type:
            return None
        title = f"{summary.period_start.isoformat()} ~ {summary.period_end.isoformat()}"
        return {"title": title, "folder_id": summary.folder_id}

    async def move(
        self, user_id: str, retro_type: str, retro_id: str, folder_id: str | None
    ) -> None:
        # 이동 API 는 RetroType 이름을 받는다 — 연간만 요약 쪽 이름(annual)과 다르다.
        kind = RetroType.YEARLY.value if retro_type == SummaryType.ANNUAL.value else retro_type
        await self._move.execute(
            MoveEntryToFolderCommand(
                entry_id=retro_id, user_id=user_id, retro_type=kind, folder_id=folder_id
            )
        )
