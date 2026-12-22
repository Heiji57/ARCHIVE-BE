"""할 일·일정 도구 — 읽기, 새로 만들기, 옮기기, 고치기, 지우기."""

import re
from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import (
    DATE,
    RANGE,
    TIME,
    Tool,
    ToolError,
    capped,
    check_name,
    check_shift,
    date_arg,
    items_arg,
    proposal_schema,
    range_arg,
    save_proposal,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.models.snapshots import TodoSnapshot
from app.ai.domain.services.untrusted import EXTERNAL_SOURCES, clean_field, clean_output

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SEARCH_LIMIT = 30
_STATUSES = ("not-start", "in-progress", "done")
# 할 일 API 와 같은 태그 한도(todo/presentation/requests)
_TAG_MAX_LEN = 20
_TAGS_MAX_COUNT = 10


# ── 읽기 ─────────────────────────────────────────────────────────────────────


def _local_hhmm(ctx: AgentContext, value: datetime | None) -> str | None:
    return value.astimezone(ctx.tz).strftime("%H:%M") if value else None


def _view(ctx: AgentContext, t: TodoSnapshot) -> dict[str, Any]:
    return {
        "id": t.id,
        "source": t.origin,
        "title": clean_field(t.title, t.origin, ctx.scan),
        "date": t.date_key,
        "status": t.status,
        "start": _local_hhmm(ctx, t.start_time),
        "end": _local_hhmm(ctx, t.end_time),
        "due": t.due_date_key,
        "tags": [clean_field(tag, t.origin, ctx.scan, _TAG_MAX_LEN) for tag in t.tags],
        "recurring": t.recurring,
    }


def _visible(ctx: AgentContext, todos: list[TodoSnapshot]) -> list[TodoSnapshot]:
    """예약 실행은 다른 사람이 쓴 할 일(초대 일정)을 모델에 넘기지 않는다."""
    if not ctx.unattended:
        return todos
    return [t for t in todos if t.origin not in EXTERNAL_SOURCES]


async def _list_todos(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    start, end = range_arg(args)
    todos = await ctx.todos.list_range(ctx.user_id, start.isoformat(), end.isoformat())
    return capped("todos", [_view(ctx, t) for t in _visible(ctx, todos)])


async def _list_events(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    start, end = range_arg(args)
    todos = await ctx.todos.list_range(ctx.user_id, start.isoformat(), end.isoformat())
    return capped("events", [_view(ctx, t) for t in _visible(ctx, todos) if t.is_timed])


async def _search_todos(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    q = str(args.get("q") or "").strip()
    if not q:
        raise ToolError("'q' is required")
    todos = await ctx.todos.search(ctx.user_id, q[:200], _SEARCH_LIMIT)
    return capped("todos", [_view(ctx, t) for t in _visible(ctx, todos)])


# ── 제안 ─────────────────────────────────────────────────────────────────────


def _at(ctx: AgentContext, day: date, hhmm: Any, key: str) -> datetime | None:
    if hhmm in (None, ""):
        return None
    if not isinstance(hhmm, str) or not _HHMM.fullmatch(hhmm):
        raise ToolError(f"'{key}' must be HH:mm")
    hh, mm = (int(x) for x in hhmm.split(":"))
    return datetime.combine(
        day, datetime.min.time().replace(hour=hh, minute=mm), ctx.tz
    ).astimezone(UTC)


def _times(
    ctx: AgentContext, day: date, item: dict[str, Any]
) -> tuple[datetime | None, datetime | None]:
    start = _at(ctx, day, item.get("start"), "start")
    end = _at(ctx, day, item.get("end"), "end")
    if start and not end:
        end = start + timedelta(minutes=ctx.settings.default_todo_minutes)
    if end and not start:
        raise ToolError("'end' needs 'start'")
    if start and end and end <= start:
        raise ToolError("'end' must be after 'start'")
    return start, end


async def _clash(
    ctx: AgentContext, day: str, start: datetime | None, end: datetime | None, exclude: str | None
) -> list[str]:
    """같은 시간에 이미 있는 할 일 id — 서버가 계산한다."""
    if start is None or end is None:
        return []
    todos = await ctx.todos.list_range(ctx.user_id, day, day)
    return [
        t.id
        for t in todos
        if t.is_timed and t.id != exclude and t.start_time < end and start < t.end_time  # type: ignore[operator]
    ]


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


async def _target(ctx: AgentContext, raw: dict[str, Any]) -> TodoSnapshot:
    todo_id = str(raw.get("todo_id") or "")
    todo = await ctx.todos.get(ctx.user_id, todo_id) if todo_id else None
    # 예약 실행에 숨긴 할 일은 id 를 알아도 다루지 못한다.
    if todo is None or not _visible(ctx, [todo]):
        raise ToolError(f"unknown todo_id {todo_id!r} — use ids from list_todos")
    return todo


def _item(
    n: int,
    todo: TodoSnapshot,
    before: dict[str, Any],
    after: dict[str, Any] | None,
    clash: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "key": f"i{n}",
        "todoId": todo.id,
        "title": todo.title,
        "before": before,
        "after": after,
        "clash": clash or [],
    }
    if todo.google_linked:
        item["effects"] = ["google_calendar"]
    return item


async def _propose_todos(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    items = []
    for n, raw in enumerate(items_arg(ctx, args), start=1):
        title, _ = clean_output(str(raw.get("title") or ""), tainted=ctx.restricted, limit=200)
        if not title:
            raise ToolError("each item needs a title")
        day = date_arg(raw, "date")
        check_shift(ctx, ctx.today, day)
        start, end = _times(ctx, day, raw)
        items.append(
            {
                "key": f"i{n}",
                "todoId": None,
                "title": title,
                "before": None,
                "after": {
                    "date_key": day.isoformat(),
                    "start_time": _iso(start),
                    "end_time": _iso(end),
                    "timezone": ctx.tz.key if start else None,
                },
                "clash": await _clash(ctx, day.isoformat(), start, end, None),
            }
        )
    return await save_proposal(ctx, "add", args.get("summary"), items)


async def _propose_moves(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    items = []
    for n, raw in enumerate(items_arg(ctx, args), start=1):
        todo = await _target(ctx, raw)
        day = date_arg(raw, "date") if raw.get("date") else date.fromisoformat(todo.date_key)
        check_shift(ctx, date.fromisoformat(todo.date_key), day)
        start, end = _times(ctx, day, raw)
        if start is None and todo.start_time is not None and todo.end_time is not None:
            # 날짜만 옮겨도 시간 있는 할 일은 벽시계 시각을 지킨 채 그날로 평행이동된다(할 일
            # 날짜 이동 정책) — 미리보기·겹침 계산을 위해 옮겨질 시각을 채운다.
            local = todo.start_time.astimezone(ctx.tz)
            start = datetime.combine(day, local.timetz().replace(tzinfo=None), ctx.tz).astimezone(
                UTC
            )
            end = start + (todo.end_time - todo.start_time)
        after: dict[str, Any] = {"date_key": day.isoformat()}
        if start is not None:
            after.update({"start_time": _iso(start), "end_time": _iso(end), "timezone": ctx.tz.key})
        before = {
            "date_key": todo.date_key,
            "start_time": _iso(todo.start_time),
            "end_time": _iso(todo.end_time),
        }
        clash = await _clash(ctx, day.isoformat(), start, end, todo.id)
        items.append(_item(n, todo, before, after, clash))
    return await save_proposal(ctx, "move", args.get("summary"), items)


def _tags(ctx: AgentContext, raw: Any, known: Collection[str]) -> list[str]:
    if not isinstance(raw, list):
        raise ToolError("'tags' must be a list — the full new tag list")
    tags = [clean_output(str(t), tainted=ctx.restricted, limit=100)[0] for t in raw]
    tags = list(dict.fromkeys(tags))
    if len(tags) > _TAGS_MAX_COUNT or any(not 1 <= len(t) <= _TAG_MAX_LEN for t in tags):
        raise ToolError(f"at most {_TAGS_MAX_COUNT} tags of 1..{_TAG_MAX_LEN} characters")
    for tag in tags:
        check_name(ctx, tag, known)
    return tags


def _changes(
    ctx: AgentContext, todo: TodoSnapshot, raw: dict[str, Any], known_tags: set[str]
) -> dict[str, Any]:
    """보낸 필드 중 지금 값과 다른 것만."""
    after: dict[str, Any] = {}
    if raw.get("title"):
        after["title"], _ = clean_output(str(raw["title"]), tainted=ctx.restricted, limit=200)
        if not after["title"]:
            raise ToolError("'title' is empty")
    if raw.get("status"):
        if raw["status"] not in _STATUSES:
            raise ToolError(f"'status' must be one of {', '.join(_STATUSES)}")
        after["status"] = raw["status"]
    if raw.get("due") is not None:
        due = date_arg(raw, "due") if raw["due"] != "" else None
        if due is not None:
            if due.isoformat() < todo.date_key:
                raise ToolError(f"'due' must be on or after the todo's date {todo.date_key}")
            current = date.fromisoformat(todo.due_date_key or todo.date_key)
            check_shift(ctx, current, due)
        after["due_date_key"] = due.isoformat() if due else None
    if raw.get("tags") is not None:
        after["tags"] = _tags(ctx, raw["tags"], known_tags | set(todo.tags))
    now = _current(todo)
    return {k: v for k, v in after.items() if v != now[k]}


def _current(todo: TodoSnapshot) -> dict[str, Any]:
    return {
        "title": todo.title,
        "status": todo.status,
        "due_date_key": todo.due_date_key,
        "tags": list(todo.tags),
    }


async def _propose_updates(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    items = []
    seen: set[str] = set()
    raw_items = items_arg(ctx, args)
    known_tags: set[str] = set()
    if ctx.workspace.tags is not None and any(raw.get("tags") for raw in raw_items):
        known_tags = {t["name"] for t in await ctx.workspace.tags.list_all(ctx.user_id)}
    for n, raw in enumerate(raw_items, start=1):
        todo = await _target(ctx, raw)
        if todo.id in seen:
            raise ToolError(f"{todo.id} appears twice — merge its changes into one item")
        seen.add(todo.id)
        after = _changes(ctx, todo, raw, known_tags)
        if not after:
            raise ToolError(f"nothing to change for {todo.id}")
        current = _current(todo)
        items.append(_item(n, todo, {k: current[k] for k in after}, after))
    return await save_proposal(ctx, "todo_update", args.get("summary"), items)


async def _propose_deletes(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for n, raw in enumerate(items_arg(ctx, args), start=1):
        todo = await _target(ctx, raw)
        if todo.recurring:
            # 반복 회차 삭제는 휴지통을 거치지 않는 규칙 변경이라 되돌릴 수 없다.
            raise ToolError(
                f"{todo.id} belongs to a repeating todo and cannot be deleted here — tell the "
                "user to delete it on the todo itself, choosing which occurrences"
            )
        if any(i["todoId"] == todo.id for i in items):
            raise ToolError(f"{todo.id} appears twice")
        before = {"date_key": todo.date_key, "title": todo.title, "status": todo.status}
        items.append(_item(n, todo, before, None))
    return await save_proposal(ctx, "todo_delete", args.get("summary"), items)


_TODO = {"type": "string", "description": "id from list_todos/search_todos"}

TOOLS = [
    Tool(
        ToolSpec(
            "list_todos",
            "List the user's todos between two dates (inclusive, max 31 days). Includes synced "
            "Google Calendar events. Times are in the user's timezone.",
            RANGE,
        ),
        _list_todos,
        ("todo",),
        ("할 일을 확인하고 있어요", "Checking your todos"),
    ),
    Tool(
        ToolSpec(
            "list_events",
            "List the user's timed schedule (todos with a time, incl. Google Calendar events) "
            "between two dates (inclusive, max 31 days).",
            RANGE,
        ),
        _list_events,
        ("calendar",),
        ("일정을 확인하고 있어요", "Checking your schedule"),
    ),
    Tool(
        ToolSpec(
            "search_todos",
            "Find todos by words in their title or description, over all dates. Use when you do "
            "not know the date; otherwise use list_todos.",
            {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        ),
        _search_todos,
        ("todo",),
        ("할 일을 찾고 있어요", "Searching your todos"),
    ),
    Tool(
        ToolSpec(
            "propose_todos",
            "Propose NEW todos. Nothing is created until the user confirms.",
            proposal_schema(
                {"title": {"type": "string"}, "date": DATE, "start": TIME, "end": TIME},
                ["title", "date"],
            ),
        ),
        _propose_todos,
        ("todo",),
    ),
    Tool(
        ToolSpec(
            "propose_moves",
            "Propose moving existing todos to another date and/or time. Nothing changes until the "
            "user confirms. Use todo ids from list_todos.",
            proposal_schema(
                {"todo_id": _TODO, "date": DATE, "start": TIME, "end": TIME}, ["todo_id"]
            ),
        ),
        _propose_moves,
        ("todo",),
    ),
    Tool(
        ToolSpec(
            "propose_updates",
            "Propose changing existing todos' title, status, due date or tags (not date/time — use "
            "propose_moves). Send only the fields to change. For a repeating todo this changes "
            "only that occurrence.",
            proposal_schema(
                {
                    "todo_id": _TODO,
                    "title": {"type": "string"},
                    "status": {"type": "string", "enum": list(_STATUSES)},
                    "due": {"type": "string", "description": "YYYY-MM-DD, or empty to clear"},
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "The full new tag list (replaces the current one)",
                    },
                },
                ["todo_id"],
            ),
        ),
        _propose_updates,
        ("todo",),
    ),
    Tool(
        ToolSpec(
            "propose_deletes",
            "Propose moving todos to the trash (restorable for 30 days). Only when the user asked "
            "to delete. Repeating todos cannot be deleted here.",
            proposal_schema({"todo_id": _TODO}, ["todo_id"]),
        ),
        _propose_deletes,
        ("todo",),
    ),
]
