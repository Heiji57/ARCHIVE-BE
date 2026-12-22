"""AI 요약(주간·월간·연간) 읽기 도구.

AI 가 커밋·일정까지 읽고 쓴 글이라 출처를 `ai_derived`(외부)로 본다.
"""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import (
    RANGE,
    UNTRUSTED_NOTE,
    Tool,
    ToolError,
    capped,
    range_arg,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_block, clean_field

_DERIVED = "ai_derived"
_MAX_DAYS = 366
_BODY = 8000


async def _list_summaries(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.summaries is not None
    start, end = range_arg(args, _MAX_DAYS)
    kind = args.get("type") or None
    if kind not in (None, "weekly", "monthly", "annual"):
        raise ToolError("'type' must be weekly, monthly or annual")
    rows = await ctx.workspace.summaries.list_range(ctx.user_id, kind, start, end)
    return capped(
        "summaries",
        [
            {
                "id": r["id"],
                "source": _DERIVED,
                "type": r["type"],
                "from": r["from"],
                "to": r["to"],
                "folder_id": r["folder_id"],
                "excerpt": clean_field(r["text"], _DERIVED, ctx.scan, 200),
            }
            for r in rows
        ],
    )


async def _read_summary(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.summaries is not None
    found = await ctx.workspace.summaries.get(ctx.user_id, str(args.get("id") or ""))
    if found is None:
        raise ToolError("unknown id — use ids from list_summaries")
    return {
        "note": UNTRUSTED_NOTE,
        "source": _DERIVED,
        "type": found["type"],
        "from": found["from"],
        "to": found["to"],
        "text": clean_block(found["text"], _DERIVED, ctx.scan, _BODY),
    }


TOOLS = [
    Tool(
        ToolSpec(
            "list_summaries",
            "List the AI-written weekly/monthly/annual summaries overlapping two dates (max 366 "
            "days). These are not the user's own retrospectives (see list_retros).",
            {
                "type": "object",
                "properties": {
                    **RANGE["properties"],
                    "type": {"type": "string", "enum": ["weekly", "monthly", "annual"]},
                },
                "required": ["from", "to"],
            },
        ),
        _list_summaries,
        ("retro",),
        ("AI 요약을 확인하고 있어요", "Checking your AI summaries"),
        unattended=False,
        port="summaries",
    ),
    Tool(
        ToolSpec(
            "read_summary",
            "Read one AI summary in full.",
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        ),
        _read_summary,
        ("retro",),
        ("AI 요약을 읽고 있어요", "Reading your AI summary"),
        unattended=False,
        port="summaries",
    ),
]
