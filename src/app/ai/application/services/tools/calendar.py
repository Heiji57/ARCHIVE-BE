"""사용자 캘린더 읽기 도구."""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import UNTRUSTED_NOTE, Tool
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_field


async def _list_calendars(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.calendars is not None
    calendars = await ctx.workspace.calendars.list_all(ctx.user_id)
    return {
        "note": UNTRUSTED_NOTE,
        "calendars": [
            {**c, "source": "user", "name": clean_field(c["name"], "user", ctx.scan, 100)}
            for c in calendars
        ],
    }


TOOLS = [
    Tool(
        ToolSpec(
            "list_calendars",
            "List the user's calendars (groups of todos such as personal, team, study).",
            {"type": "object", "properties": {}},
        ),
        _list_calendars,
        ("calendar",),
        ("캘린더를 확인하고 있어요", "Checking your calendars"),
        port="calendars",
    ),
]
