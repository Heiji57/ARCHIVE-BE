"""설정 읽기 도구."""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import Tool
from app.ai.domain.models.agent import ToolSpec


async def _get_settings(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    s = ctx.settings
    return {
        "today": ctx.today.isoformat(),
        "timezone": ctx.tz.key,
        "weekStart": s.week_start,
        "workSchedule": s.work_schedule.to_dict(),
        "defaultTodoMinutes": s.default_todo_minutes,
    }


TOOLS = [
    Tool(
        ToolSpec(
            "get_settings",
            "Get today's date, timezone, week start, work hours and default todo length.",
            {"type": "object", "properties": {}},
        ),
        _get_settings,
        step=("설정을 확인하고 있어요", "Checking your settings"),
    ),
]
