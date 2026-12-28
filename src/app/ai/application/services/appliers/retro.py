"""회고 제안 — 새 회고, 섹션 고치기, 휴지통으로, GitHub 로 보내기."""

from typing import Any

from app.ai.application.ports import PublishPort, RetroPort
from app.ai.domain.models.conversation import Proposal


class RetroDraftApplier:
    def __init__(self, retros: RetroPort) -> None:
        self._retros = retros

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        return False  # 이미 있으면 만들기 규칙이 409 JOURNAL_ENTRY_ALREADY_EXISTS

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        after = item["after"]
        entry_id = await self._retros.create_draft(
            user_id,
            after["date_key"],
            after["content"],
            origin=origin,
            retro_type=after.get("retro_type", "daily"),
        )
        return {"entry_id": entry_id, "created": True, "content": after["content"]}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        entry = await self._retros.get(user_id, record["entry_id"])
        # 적용 뒤 사용자가 고쳤거나 지운 회고는 건드리지 않는다 — 편집을 잃지 않게.
        if entry is None or entry.get("content") != record.get("content"):
            return False
        await self._retros.delete(user_id, record["entry_id"])
        return True


class RetroEditApplier:
    def __init__(self, retros: RetroPort) -> None:
        self._retros = retros

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        entry = await self._retros.get(user_id, item["entryId"])
        return entry is None or entry["content"] != item["before"]["content"]

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        content = item["after"]["content"]
        await self._retros.update_content(user_id, item["entryId"], content, origin=origin)
        return {
            "entry_id": item["entryId"],
            "created": False,
            "previous": {"content": item["before"]["content"]},
            "content": content,
        }

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        entry = await self._retros.get(user_id, record["entry_id"])
        if entry is None or entry["content"] != record["content"]:
            return False
        # 출처(ai_tainted·ai_commit)는 되돌려도 남는다.
        # 비어 있을 때만 채우고 지우지 않는 규칙(안전한 쪽).
        await self._retros.update_content(
            user_id, record["entry_id"], record["previous"]["content"]
        )
        return True


class RetroDeleteApplier:
    def __init__(self, retros: RetroPort) -> None:
        self._retros = retros

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        entry = await self._retros.get(user_id, item["entryId"])
        return entry is None or entry["content"] != item["before"]["content"]

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        await self._retros.delete(user_id, item["entryId"])
        return {"entry_id": item["entryId"], "created": False, "deleted": True}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        # 이미 되살렸거나 완전히 지웠거나, 그 날짜에 새 회고를 썼으면 False
        return await self._retros.restore(user_id, record["entry_id"])


class RetroPushApplier:
    """밖으로 나간 커밋은 되돌리지 않는다. 항목은 늘 하나 — 반만 나가는 일이 없게."""

    def __init__(self, retros: RetroPort, publish: PublishPort) -> None:
        self._retros = retros
        self._publish = publish

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        entry = await self._retros.get(user_id, item["entryId"])
        target = await self._publish.target(user_id)
        # 사용자가 카드에서 본 글·저장소·공개 여부 그대로일 때만 내보낸다.
        return (
            entry is None
            or entry["content"] != item["before"]["content"]
            or target is None
            or target != item["after"]
        )

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        result = await self._publish.push(user_id, item["entryId"])
        return {"entry_id": item["entryId"], "created": False, **result}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        return False
