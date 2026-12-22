"""할 일 제안 — 새로 만들기, 날짜·시간과 제목·상태·마감·태그 바꾸기, 휴지통으로."""

from datetime import datetime
from typing import Any

from app.ai.application.ports import TodoPort
from app.ai.application.services.appliers.base import parse_dt, proposal_source
from app.ai.domain.models.conversation import Proposal
from app.ai.domain.models.snapshots import TodoSnapshot


def _same_instant(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is b
    return datetime.fromisoformat(str(a)) == datetime.fromisoformat(str(b))


def matches(todo: TodoSnapshot, values: dict[str, Any]) -> bool:
    """values 에 있는 필드가 지금 할 일과 같은지."""
    times: dict[str, datetime | None] = {"start_time": todo.start_time, "end_time": todo.end_time}
    plain: dict[str, Any] = {
        "date_key": todo.date_key,
        "title": todo.title,
        "status": todo.status,
        "due_date_key": todo.due_date_key,
        "tags": list(todo.tags),
    }
    for key, expected in values.items():
        if key in plain and plain[key] != expected:
            return False
        if key in times:
            value = times[key]
            if not _same_instant(value.isoformat() if value else None, expected):
                return False
    return True


class TodoAddApplier:
    def __init__(self, todos: TodoPort) -> None:
        self._todos = todos

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        return False

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        after = item["after"]
        todo_id = await self._todos.create(
            user_id,
            item["title"],
            after["date_key"],
            parse_dt(after.get("start_time")),
            parse_dt(after.get("end_time")),
            after.get("timezone"),
            origin=origin,
        )
        return {"todo_id": todo_id, "created": True, "after": after}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        todo = await self._todos.get(user_id, record["todo_id"])
        after = {k: v for k, v in record["after"].items() if k != "timezone"}
        if todo is None or not matches(todo, after) or todo.title != item["title"]:
            return False
        await self._todos.delete(user_id, record["todo_id"])
        return True


class TodoPatchApplier:
    """`move` 와 `todo_update` — 둘 다 할 일의 몇 필드를 바꾼다."""

    def __init__(self, todos: TodoPort) -> None:
        self._todos = todos

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        todo = await self._todos.get(user_id, item["todoId"])
        return todo is None or not matches(todo, item["before"])

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        after = item["after"]
        previous = {k: item["before"].get(k) for k in after if k != "timezone"}
        if "start_time" in after:
            current = await self._todos.get(user_id, item["todoId"])
            previous["timezone"] = current.timezone if current else None
        # 출처를 붙여 남긴다 — 제안대로 옮긴 것은 미룸으로 안 세고, 되돌리면 기록을 지운다.
        todo_id = await self._todos.apply_patch(
            user_id, item["todoId"], after, source=proposal_source(proposal)
        )
        if origin and ({"title", "tags"} & after.keys()):
            await self._todos.mark_origin(user_id, todo_id, origin)
        return {"todo_id": todo_id, "created": False, "previous": previous, "after": after}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        todo = await self._todos.get(user_id, record["todo_id"])
        after = {k: v for k, v in record["after"].items() if k != "timezone"}
        if todo is None or not matches(todo, after):
            return False
        due = record["previous"].get("due_date_key")
        if due is not None and due < record["previous"].get("date_key", todo.date_key):
            # 적용 뒤 사용자가 날짜를 옮겨 이전 마감이 할 일보다 앞서게 됐다 — 이 항목만 건너뛴다.
            return False
        # 되돌림은 행동 학습에 새 옮김·시간 정함으로 세지 않는다(적용을 지우는 것)
        await self._todos.apply_patch(user_id, record["todo_id"], record["previous"], observe=False)
        return True


class TodoDeleteApplier:
    def __init__(self, todos: TodoPort) -> None:
        self._todos = todos

    async def is_stale(self, user_id: str, item: dict[str, Any]) -> bool:
        todo = await self._todos.get(user_id, item["todoId"])
        # 그사이 반복으로 바꾼 할 일은 휴지통으로 보낼 수 없다.
        return todo is None or todo.recurring or not matches(todo, item["before"])

    async def apply(
        self, user_id: str, proposal: Proposal, item: dict[str, Any], origin: str | None
    ) -> dict[str, Any]:
        await self._todos.delete(user_id, item["todoId"])
        return {"todo_id": item["todoId"], "created": False, "deleted": True}

    async def undo(self, user_id: str, item: dict[str, Any], record: dict[str, Any]) -> bool:
        # 이미 되살렸거나 완전히 지웠으면 False
        return await self._todos.restore(user_id, record["todo_id"])
