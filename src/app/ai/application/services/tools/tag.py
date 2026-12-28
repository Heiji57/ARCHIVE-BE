"""태그 도구 — 목록, 이름 바꾸기·합치기·지우기 제안.

할 일 하나의 태그는 propose_updates 로 바꾼다."""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import (
    Tool,
    ToolError,
    capped,
    check_name,
    items_arg,
    proposal_schema,
    save_proposal,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_field, clean_output

_MAX_LEN = 20  # 할 일 API 의 태그 길이


async def _list_tags(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.tags is not None
    return capped(
        "tags",
        [
            {
                "source": "user",
                "name": clean_field(t["name"], "user", ctx.scan, 100),
                "count": t["count"],
            }
            for t in await ctx.workspace.tags.list_all(ctx.user_id)
        ],
    )


async def _propose_tag_renames(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.tags is not None
    raw_items = items_arg(ctx, args)
    counts = {t["name"]: t["count"] for t in await ctx.workspace.tags.list_all(ctx.user_id)}
    items: list[dict[str, Any]] = []
    # 한 제안 안에서 만들어지는 이름도 '이미 있는 태그'다 — a→c, b→c 의 둘째는 합치기.
    names = set(counts)
    used: set[str] = set()
    for n, raw in enumerate(raw_items, start=1):
        name = str(raw.get("name") or "")
        if name not in counts:
            raise ToolError(f"unknown tag {name!r} — use names from list_tags")
        if name in used:
            raise ToolError(f"{name!r} is already part of this proposal")
        wanted = str(raw.get("new_name") or "")
        new_name, _ = clean_output(wanted, tainted=ctx.restricted, limit=100)
        if not 1 <= len(new_name) <= _MAX_LEN or new_name == name:
            raise ToolError(f"'new_name' must be a different name of 1..{_MAX_LEN} characters")
        check_name(ctx, new_name, names)
        merge = new_name in names
        names.add(new_name)
        used |= {name, new_name} if not merge else {name}
        items.append(
            {
                "key": f"i{n}",
                "todoId": None,
                "title": name,
                "before": {"name": name, "count": counts[name]},
                "after": {"name": new_name, "merge": merge},
                "clash": [],
                # 합치고 나면 어느 할 일이 어느 태그였는지 남지 않는다.
                "undoable": not merge,
            }
        )
    return await save_proposal(ctx, "tag_rename", args.get("summary"), items)


async def _propose_tag_deletes(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.tags is not None
    raw_items = items_arg(ctx, args)
    counts = {t["name"]: t["count"] for t in await ctx.workspace.tags.list_all(ctx.user_id)}
    items: list[dict[str, Any]] = []
    for n, raw in enumerate(raw_items, start=1):
        name = str(raw.get("name") or "")
        if name not in counts:
            raise ToolError(f"unknown tag {name!r} — use names from list_tags")
        if any(i["title"] == name for i in items):
            raise ToolError(f"{name!r} appears twice")
        items.append(
            {
                "key": f"i{n}",
                "todoId": None,
                "title": name,
                "before": {"name": name, "count": counts[name]},
                "after": None,
                "clash": [],
            }
        )
    return await save_proposal(ctx, "tag_delete", args.get("summary"), items)


TOOLS = [
    Tool(
        ToolSpec(
            "list_tags",
            "List the user's todo tags with how many todos use each.",
            {"type": "object", "properties": {}},
        ),
        _list_tags,
        ("todo",),
        ("태그를 확인하고 있어요", "Checking your tags"),
        port="tags",
    ),
    Tool(
        ToolSpec(
            "propose_tag_renames",
            "Propose renaming tags on ALL todos that use them. Renaming to a tag that already "
            "exists merges the two, which cannot be undone — say so to the user. For one todo's "
            "tags use propose_updates.",
            proposal_schema(
                {"name": {"type": "string"}, "new_name": {"type": "string"}}, ["name", "new_name"]
            ),
        ),
        _propose_tag_renames,
        ("todo",),
        port="tags",
    ),
    Tool(
        ToolSpec(
            "propose_tag_deletes",
            "Propose removing tags from ALL todos that use them (the todos stay). Only when the "
            "user asked to delete a tag. To take a tag off one todo use propose_updates.",
            proposal_schema({"name": {"type": "string"}}, ["name"]),
        ),
        _propose_tag_deletes,
        ("todo",),
        unattended=False,
        port="tags",
    ),
]
