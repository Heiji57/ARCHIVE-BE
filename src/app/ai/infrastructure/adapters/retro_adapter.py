"""AI 포트 → 회고 모듈. 쓰기는 POST·PUT /entries 와 같은 규칙·후속 작업(임베딩)을 탄다."""

from datetime import date, timedelta
from typing import Any

from app.retrospective.application.dtos.commands import CreateEntryCommand, UpsertEntryCommand
from app.retrospective.application.use_cases.create_entry import CreateEntryUseCase
from app.retrospective.application.use_cases.delete_entry import DeleteEntryUseCase
from app.retrospective.application.use_cases.entry_trash import EntryTrashUseCase
from app.retrospective.application.use_cases.upsert_entry import UpsertEntryUseCase
from app.retrospective.domain.constants.retro_template_defaults import DEFAULT_CONTENT
from app.retrospective.domain.exceptions.exceptions import (
    JournalEntryAlreadyExistsException,
    JournalEntryNotFoundException,
)
from app.retrospective.domain.models.journal_entry import JournalEntry
from app.retrospective.domain.models.value_objects import RetroType
from app.retrospective.domain.repositories.repository import (
    IJournalEntryRepository,
    IRetroTemplateRepository,
)
from app.settings.domain.repositories.repository import IUserSettingsRepository
from app.topic.domain.repositories.repository import IEmbeddingQueueRepository

_EXCERPT = 300


def _full(e: JournalEntry) -> dict[str, Any]:
    return {
        "id": e.id,
        "date": e.date_key,
        "type": e.retro_type.value,
        "title": e.title,
        "content": e.content,
        "origin": e.external_origin or "user",
    }


class RetroAdapter:
    def __init__(
        self,
        entry_repo: IJournalEntryRepository,
        create_uc: CreateEntryUseCase,
        delete_uc: DeleteEntryUseCase,
        queue_repo: IEmbeddingQueueRepository,
        upsert_uc: UpsertEntryUseCase,
        template_repo: IRetroTemplateRepository,
        settings_repo: IUserSettingsRepository,
        trash: EntryTrashUseCase,
    ) -> None:
        self._entries = entry_repo
        self._create = create_uc
        self._delete = delete_uc
        self._queue = queue_repo
        self._upsert = upsert_uc
        self._templates = template_repo
        self._settings = settings_repo
        self._trash = trash

    async def search(self, user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
        entries, _ = await self._entries.find_by_full_text(user_id, query, page=1, size=limit)
        return [
            {
                "id": e.id,
                "date": e.date_key,
                "type": e.retro_type.value,
                "title": e.title,
                "excerpt": e.content[:_EXCERPT],
                "origin": e.external_origin or "user",
            }
            for e in entries
        ]

    async def list_range(self, user_id: str, start: date, end: date) -> list[dict[str, Any]]:
        entries = await self._entries.find_by_period(user_id, start, end)
        return [
            {
                "id": e.id,
                "date": e.date_key,
                "type": e.retro_type.value,
                "title": e.title,
                "origin": e.external_origin or "user",
                "folder_id": e.folder_id,
            }
            for e in entries
        ]

    async def find(self, user_id: str, date_key: str, retro_type: str) -> dict[str, Any] | None:
        entry = await self._entries.find_by_date_key(user_id, date_key, retro_type)
        if entry is None and retro_type == RetroType.WEEKLY.value:
            entry = await self._weekly_near(user_id, date.fromisoformat(date_key))
        return _full(entry) if entry else None

    async def _weekly_near(self, user_id: str, start: date) -> JournalEntry | None:
        """주 시작일이 아닌 날짜로 저장된 그 주의 주간 회고 — 주 시작 요일 설정을 바꾸기 전에 쓴 것
        등. 월요일 시작이면 하루 앞(일요일 시작이던 같은 주)부터 본다."""
        first = start - timedelta(days=1 if start.weekday() == 0 else 0)
        found = [
            e
            for e in await self._entries.find_by_period(user_id, first, first + timedelta(days=6))
            if e.retro_type == RetroType.WEEKLY
        ]
        return min(
            found, key=lambda e: abs((date.fromisoformat(e.date_key) - start).days), default=None
        )

    async def get_template(self, user_id: str, retro_type: str) -> str:
        kind = RetroType(retro_type)
        settings = await self._settings.find_by_user_id(user_id)
        active = settings.active_retro_template_id_for(retro_type) if settings else None
        template = await self._templates.find_by_id(active, user_id) if active else None
        if template is None or template.retro_type != kind:
            template = await self._templates.find_default_for_type(user_id, kind)
        # 비워 둔 템플릿도 사용자의 선택이지만, 채울 틀이 없으므로 앱 표준을 쓴다.
        return template.content if template and template.content.strip() else DEFAULT_CONTENT[kind]

    async def update_content(
        self, user_id: str, entry_id: str, content: str, origin: str | None = None
    ) -> None:
        entry = await self._entries.find_by_id(entry_id, user_id)
        if entry is None:
            raise JournalEntryNotFoundException()
        await self._upsert.execute(
            UpsertEntryCommand(
                entry_id=entry_id,
                user_id=user_id,
                date_key=entry.date_key,
                title=entry.title,
                content=content,
                retro_type=entry.retro_type.value,
            )
        )
        if origin:
            await self._entries.set_external_origin(entry_id, user_id, origin)
        await self._queue.enqueue("entry", entry_id, user_id)

    async def create_draft(
        self,
        user_id: str,
        date_key: str,
        content: str,
        origin: str | None = None,
        retro_type: str = "daily",
    ) -> str:
        if retro_type == RetroType.WEEKLY.value and await self._weekly_near(
            user_id, date.fromisoformat(date_key)
        ):
            # 제안한 뒤 같은 주의 다른 날짜로 쓴 주간 회고 — 만들면 한 주에 둘이 된다.
            raise JournalEntryAlreadyExistsException()
        entry = await self._create.execute(
            CreateEntryCommand(
                user_id=user_id,
                date_key=date_key,
                title=None,
                content=content,
                retro_type=retro_type,
            )
        )
        if origin:
            # 오염된 제안으로 만든 회고 — 이후 AI 차례가 외부 데이터로 다룬다(세탁 방지).
            await self._entries.set_external_origin(entry.id, user_id, origin)
        await self._queue.enqueue("entry", entry.id, user_id)
        return entry.id

    async def get(self, user_id: str, entry_id: str) -> dict[str, Any] | None:
        entry = await self._entries.find_by_id(entry_id, user_id)
        return _full(entry) if entry else None

    async def delete(self, user_id: str, entry_id: str) -> None:
        # 일반 삭제와 같이 휴지통으로 — 청크는 남긴다(매칭에서만 빠지고, 되살리면 그대로 쓰인다).
        await self._delete.execute(entry_id=entry_id, user_id=user_id)

    async def restore(self, user_id: str, entry_id: str) -> bool:
        trashed = next((e for e in await self._trash.list(user_id) if e.id == entry_id), None)
        if trashed is None or await self._entries.find_by_date_key(
            user_id, trashed.date_key, trashed.retro_type.value
        ):
            return False
        return await self._trash.restore(user_id, entry_id) is not None
