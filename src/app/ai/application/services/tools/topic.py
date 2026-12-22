"""주제와 주제 정리 읽기 도구.

정리 글은 AI 가 커밋·일정까지 읽고 쓴 글이라 출처를 `ai_derived`(외부)로 본다.
"""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import (
    UNTRUSTED_NOTE,
    Tool,
    ToolError,
    capped,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_block, clean_field

_DERIVED = "ai_derived"
_BODY = 8000


async def _list_topics(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.topics is not None
    return capped(
        "topics",
        [
            {
                "id": t["id"],
                "source": "user",
                "name": clean_field(t["name"], "user", ctx.scan, 100),
                "description": clean_field(t["description"], "user", ctx.scan),
                "has_digest": t["has_digest"],
            }
            for t in await ctx.workspace.topics.list_all(ctx.user_id)
        ],
    )


async def _read_topic(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.topics is not None
    found = await ctx.workspace.topics.digest(ctx.user_id, str(args.get("id") or ""))
    if found is None:
        raise ToolError("unknown id — use ids from list_topics")
    if not found["content"]:
        return {"digest": None, "hint": "not organized yet — the user can do it on the topic page"}
    return {
        "note": UNTRUSTED_NOTE,
        "source": _DERIVED,
        "covers_until": found["up_to"],
        "digest": clean_block(found["content"], _DERIVED, ctx.scan, _BODY),
    }


_ID = {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}
_NONE: dict[str, Any] = {"type": "object", "properties": {}}

TOOLS = [
    Tool(
        ToolSpec("list_topics", "List the topics the user collects retros and todos under.", _NONE),
        _list_topics,
        ("retro",),
        ("주제를 확인하고 있어요", "Checking your topics"),
        port="topics",
    ),
    Tool(
        ToolSpec("read_topic", "Read the AI-written digest of one topic.", _ID),
        _read_topic,
        ("retro",),
        ("주제 정리를 읽고 있어요", "Reading your topic digest"),
        unattended=False,
        port="topics",
    ),
]
