"""AI 포트 → 태그(할 일 모듈). 쓰기는 PATCH·DELETE /todos/tags/{name} 와 같은 규칙."""

from dataclasses import asdict
from typing import Any

from app.todo.application.use_cases.manage_tags import (
    DeletedTag,
    DeleteTagUseCase,
    ListTagsUseCase,
    RestoreTagUseCase,
    UpdateTagCommand,
    UpdateTagUseCase,
)


class TagAdapter:
    def __init__(
        self,
        list_uc: ListTagsUseCase,
        update_uc: UpdateTagUseCase,
        delete_uc: DeleteTagUseCase,
        restore_uc: RestoreTagUseCase,
    ) -> None:
        self._list = list_uc
        self._update = update_uc
        self._delete = delete_uc
        self._restore = restore_uc

    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        tags = await self._list.execute(user_id)
        return [
            {"name": t.name, "count": t.count} for t in sorted(tags, key=lambda t: -t.count)
        ]

    async def rename(self, user_id: str, name: str, new_name: str) -> None:
        await self._update.execute(UpdateTagCommand(user_id=user_id, name=name, new_name=new_name))

    async def delete(self, user_id: str, name: str) -> dict[str, Any]:
        return asdict(await self._delete.execute(user_id, name))

    async def restore(self, user_id: str, deleted: dict[str, Any]) -> None:
        await self._restore.execute(user_id, DeletedTag(**deleted))
