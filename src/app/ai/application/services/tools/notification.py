"""알림 읽기 도구 — 알림 글에는 초대 일정 제목이 섞일 수 있어 외부 데이터로 본다."""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import UNTRUSTED_NOTE, Tool
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_field

_NOTIFICATIONS = 30


async def _list_notifications(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.notifications is not None
    rows = await ctx.workspace.notifications.recent(
        ctx.user_id, _NOTIFICATIONS, args.get("unread_only") is True
    )
    return {
        "note": UNTRUSTED_NOTE,
        "notifications": [
            {
                "source": "notification",
                "category": n["category"],
                "title": clean_field(n["title"], "notification", ctx.scan, 100),
                "message": clean_field(n["message"], "notification", ctx.scan),
                "read": n["read"],
                "at": n["at"].astimezone(ctx.tz).strftime("%Y-%m-%d %H:%M"),
            }
            for n in rows
        ],
    }


TOOLS = [
    Tool(
        ToolSpec(
            "list_notifications",
            f"List the user's latest {_NOTIFICATIONS} app notifications.",
            {"type": "object", "properties": {"unread_only": {"type": "boolean"}}},
        ),
        _list_notifications,
        ("todo",),
        ("알림을 확인하고 있어요", "Checking your notifications"),
        unattended=False,  # 알림 글에는 초대 일정 제목이 섞일 수 있다
        port="notifications",
    ),
]
