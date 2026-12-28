"""AI 요약(주간·월간·연간) 도구 — 읽기, 만들기 제안.

AI 가 커밋·일정까지 읽고 쓴 글이라 출처를 `ai_derived`(외부)로 본다.
"""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import (
    DATE,
    RANGE,
    SUMMARY,
    UNTRUSTED_NOTE,
    Tool,
    ToolError,
    capped,
    check_cap,
    date_arg,
    range_arg,
    save_proposal,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_block, clean_field

_DERIVED = "ai_derived"
_TYPES = ("weekly", "monthly", "annual")
_MAX_DAYS = 366
_BODY = 8000


async def _list_summaries(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    assert ctx.workspace.summaries is not None
    start, end = range_arg(args, _MAX_DAYS)
    kind = args.get("type") or None
    if kind not in (None, *_TYPES):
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


async def _propose_summary(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """한 번에 요약 하나 — 생성 횟수(Redis)는 롤백되지 않아 여러 개를 묶으면 반만 세어질 수 있다."""
    assert ctx.workspace.summaries is not None
    check_cap(ctx, 1)
    kind = str(args.get("type") or "")
    if kind not in _TYPES:
        raise ToolError("'type' must be weekly, monthly or annual")
    day = date_arg(args, "date")
    plan = await ctx.workspace.summaries.plan(ctx.user_id, kind, day)
    if plan["from"] > ctx.today.isoformat():
        raise ToolError("that period has not started yet")
    if plan["busy"]:
        raise ToolError("that summary is being generated right now — tell the user to wait")
    if plan["used"] >= plan["limit"]:
        hours = -(-plan["retry_after_seconds"] // 3600)
        raise ToolError(
            f"the limit of {plan['limit']} {kind} summaries in 7 days is used up — tell the user "
            f"to try again in about {hours} hours"
        )
    current = plan["current"]
    item: dict[str, Any] = {
        "key": "i1",
        "todoId": None,
        "title": f"{plan['from']} ~ {plan['to']}",
        # 이미 있으면 다시 만든다 — 지금 글(고친 것 포함)은 사라진다.
        "before": current
        and {"summary_id": current["id"], "content": current["text"], "edited": current["edited"]},
        "after": {
            "summary_type": kind,
            "from": plan["from"],
            "to": plan["to"],
            # 아직 안 끝난 기간 — 완성된 요약은 자동 요약이 다시 만들지 않는다.
            "ongoing": plan["to"] >= ctx.today.isoformat(),
            "remaining": plan["limit"] - plan["used"],
        },
        "clash": [],
        "undoable": False,
    }
    return await save_proposal(ctx, "summary_generate", args.get("summary"), [item])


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
                    "type": {"type": "string", "enum": list(_TYPES)},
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
    Tool(
        ToolSpec(
            "propose_summary",
            "Propose generating ONE AI summary (weekly/monthly/annual) for the period containing a "
            "date. Only when the user asked for an AI summary; to write a retrospective use "
            "propose_retro_draft. If one exists it is written again and the current text, "
            "including the user's edits, is lost — say so. It cannot be undone, and generation "
            "takes a while after the user applies it.",
            {
                "type": "object",
                "properties": {
                    "summary": SUMMARY,
                    "type": {"type": "string", "enum": list(_TYPES)},
                    "date": DATE,
                },
                "required": ["summary", "type", "date"],
            },
        ),
        _propose_summary,
        ("retro",),
        unattended=False,
        port="summaries",
    ),
]
