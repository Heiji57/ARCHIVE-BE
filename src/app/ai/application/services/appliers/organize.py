"""정리 제안 — 태그 이름 바꾸기·합치기·지우기, 회고를 폴더로."""

from typing import Any

from app.ai.application.ports import FolderPort, TagPort
from app.ai.domain.models.conversation import Proposal


class TagRenameApplier:
    def __init__(self, tags: TagPort) -> None:
        self._tags = tags

    async def _counts(self, user_id: str) -> dict[str, int]:
        return {t["name"]: t["count"] for t in await self._tags.list_all(user_id)}

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        counts = await self._counts(user_id)
        before, after = item["before"], item["after"]
        # 카드가 보여 준 할 일 수와 다르면 다시 보게 한다(합치기는 되돌릴 수 없다).
        # 이름만 바꾼다고 보여 줬는데 그사이 같은 이름의 태그가 생겼으면 합쳐져 버린다.
        return counts.get(before["name"]) != before["count"] or (
            not after["merge"] and after["name"] in counts
        )

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        name, new_name = item["before"]["name"], item["after"]["name"]
        merged = new_name in await self._counts(user_id)
        await self._tags.rename(user_id, name, new_name)
        counts = await self._counts(user_id)
        return {
            "name": name,
            "new_name": new_name,
            "merged": merged,
            "count": counts.get(new_name, 0),
            "created": False,
        }

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        counts = await self._counts(user_id)
        # 합쳤거나, 적용 뒤 그 태그를 쓰는 할 일이 늘거나 줄었으면 되돌리지 않는다 — 다른 할 일의
        # 태그까지 바꾸게 된다.
        if (
            record["merged"]
            or record["name"] in counts
            or counts.get(record["new_name"]) != record["count"]
        ):
            return False
        await self._tags.rename(user_id, record["new_name"], record["name"])
        return True


class TagDeleteApplier:
    def __init__(self, tags: TagPort) -> None:
        self._tags = tags

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        # 카드가 보여 준 할 일 수와 다르면 다시 보게 한다 — 모르는 할 일에서까지 빠지지 않게.
        before = item["before"]
        counts = {t["name"]: t["count"] for t in await self._tags.list_all(user_id)}
        return bool(counts.get(before["name"]) != before["count"])

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        deleted = await self._tags.delete(user_id, item["before"]["name"])
        return {"created": False, "deleted": True, "previous": deleted}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        await self._tags.restore(user_id, record["previous"])
        return True


class FolderMoveApplier:
    def __init__(self, folders: FolderPort) -> None:
        self._folders = folders

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        after = item["after"]
        found = await self._folders.locate(user_id, after["retro_type"], item["entryId"])
        if found is None or found["folder_id"] != item["before"]["folder_id"]:
            return True
        return after["folder_id"] is not None and not await self._exists(
            user_id, after["folder_id"]
        )

    async def _exists(self, user_id: str, folder_id: str) -> bool:
        return any(f["id"] == folder_id for f in await self._folders.list_all(user_id))

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        after = item["after"]
        folder_id = after["folder_id"] or await self._folders.ensure(user_id, after["folder_name"])
        await self._folders.move(user_id, after["retro_type"], item["entryId"], folder_id)
        return {
            "entry_id": item["entryId"],
            "created": False,
            "previous": {"folder_id": item["before"]["folder_id"]},
            "folder_id": folder_id,
        }

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        retro_type = item["after"]["retro_type"]
        found = await self._folders.locate(user_id, retro_type, record["entry_id"])
        previous = record["previous"]["folder_id"]
        if found is None or found["folder_id"] != record["folder_id"]:
            return False
        if previous is not None and not await self._exists(user_id, previous):
            return False
        # 새로 만든 폴더는 비어도 남긴다 — 그사이 사용자가 쓰고 있을 수 있다.
        await self._folders.move(user_id, retro_type, record["entry_id"], previous)
        return True
