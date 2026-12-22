"""회고 폴더 도구 — 목록, 폴더로 옮기기 제안."""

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

_FOLDER_NAME = 120  # 폴더 API 와 같은 한도
_MOVABLE = ("daily", "weekly", "monthly", "annual")


async def _list_folders(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.folders is not None
    return capped(
        "folders",
        [
            {
                "id": f["id"],
                "source": "user",
                "name": clean_field(f["name"], "user", ctx.scan, _FOLDER_NAME),
                "parent_id": f["parent_id"],
            }
            for f in await ctx.workspace.folders.list_all(ctx.user_id)
        ],
    )


async def _propose_folder_moves(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.folders is not None
    raw_items = items_arg(ctx, args)
    folders = {f["id"]: f["name"] for f in await ctx.workspace.folders.list_all(ctx.user_id)}
    items: list[dict[str, Any]] = []
    for n, raw in enumerate(raw_items, start=1):
        retro_id, retro_type = str(raw.get("retro_id") or ""), str(raw.get("type") or "")
        if retro_type not in _MOVABLE:
            raise ToolError(f"'type' must be one of {', '.join(_MOVABLE)}")
        if any(i["entryId"] == retro_id for i in items):
            raise ToolError(f"{retro_id} appears twice")
        found = await ctx.workspace.folders.locate(ctx.user_id, retro_type, retro_id)
        if found is None:
            raise ToolError(
                f"unknown {retro_type} id {retro_id!r} — daily ids come from list_retros, "
                "weekly/monthly/annual ids from list_summaries (the user's own weekly "
                "retrospectives cannot be put in folders)"
            )
        folder_id = str(raw.get("folder_id") or "") or None
        name, _ = clean_output(
            str(raw.get("new_folder") or ""), tainted=ctx.restricted, limit=_FOLDER_NAME
        )
        if bool(folder_id) == bool(name):
            raise ToolError("each item needs exactly one of 'folder_id' or 'new_folder'")
        if name:
            check_name(ctx, name, folders.values())
        if folder_id is not None and folder_id not in folders:
            raise ToolError(f"unknown folder_id {folder_id!r} — use ids from list_folders")
        if folder_id is not None and folder_id == found["folder_id"]:
            raise ToolError(f"{retro_id} is already in that folder")
        current = found["folder_id"]
        items.append(
            {
                "key": f"i{n}",
                "todoId": None,
                "entryId": retro_id,
                "title": found["title"],
                "before": {"folder_id": current, "folder_name": folders.get(current or "")},
                "after": {
                    "retro_type": retro_type,
                    "folder_id": folder_id,
                    "folder_name": folders[folder_id] if folder_id else name,
                },
                "clash": [],
            }
        )
    return await save_proposal(ctx, "folder_move", args.get("summary"), items)


TOOLS = [
    Tool(
        ToolSpec(
            "list_folders",
            "List the folders the user files retrospectives in.",
            {"type": "object", "properties": {}},
        ),
        _list_folders,
        ("retro",),
        ("폴더를 확인하고 있어요", "Checking your folders"),
        port="folders",
    ),
    Tool(
        ToolSpec(
            "propose_folder_moves",
            "Propose filing daily retrospectives (ids from list_retros) or AI summaries (ids from "
            "list_summaries) into a folder: an existing one or a new top-level one.",
            proposal_schema(
                {
                    "retro_id": {"type": "string"},
                    "type": {"type": "string", "enum": list(_MOVABLE)},
                    "folder_id": {"type": "string"},
                    "new_folder": {"type": "string", "description": "Name, instead of folder_id"},
                },
                ["retro_id", "type"],
            ),
        ),
        _propose_folder_moves,
        ("retro",),
        port="folders",
    ),
]
