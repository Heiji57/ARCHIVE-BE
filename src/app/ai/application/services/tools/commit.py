"""GitHub 도구 — 커밋 읽기, 회고 보내기 제안."""

from datetime import date
from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools.base import (
    DATE,
    RANGE,
    SUMMARY,
    Tool,
    ToolError,
    capped,
    check_cap,
    date_arg,
    range_arg,
    save_proposal,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services.untrusted import clean_field
from app.shared.domain.utils.period import week_start_of


async def _list_commits(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    start, end = range_arg(args)
    commits = await ctx.commits.list_range(ctx.user_id, start, end)
    if ctx.allowed_tools is not None and any(not c.get("own") for c in commits):
        ctx.unverified_commits = True
    return capped(
        "commits",
        [
            {
                "source": "github",
                "date": c.get("date"),
                "repository": clean_field(c.get("repository"), "github", ctx.scan, 100),
                "message": clean_field(c.get("message"), "github", ctx.scan),
            }
            for c in commits
        ],
    )


async def _propose_retro_push(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """한 번에 회고 하나 — GitHub 커밋은 롤백할 수 없어 여러 개를 묶으면 반만 나갈 수 있다."""
    assert ctx.workspace.publish is not None
    check_cap(ctx, 1)
    retro_type = str(args.get("type") or "daily")
    day: date = date_arg(args, "date")
    if retro_type == "weekly":
        day = week_start_of(day, ctx.settings.week_start)
    found = await ctx.retros.find(ctx.user_id, day.isoformat(), retro_type)
    if found is None:
        raise ToolError(f"no {retro_type} retrospective for {day.isoformat()}")
    if not found["content"].strip():
        raise ToolError("this retrospective is empty")
    # 다른 사람이 쓴 데이터로 만든 회고면 내보내기 전에도 경고·확인을 거친다.
    ctx.scan.sources.add(str(found.get("origin") or "user"))
    target = await ctx.workspace.publish.target(ctx.user_id)
    if target is None:
        raise ToolError(
            "no GitHub repository is set for retrospectives — tell the user to choose one in "
            "settings"
        )
    item = {
        "key": "i1",
        "todoId": None,
        "entryId": found["id"],
        "title": found.get("title") or day.isoformat(),
        "before": {
            "date_key": found["date"],
            "retro_type": retro_type,
            "content": found["content"],
        },
        "after": {"repository": target["repository"], "private": target["private"]},
        "clash": [],
        "undoable": False,
    }
    return await save_proposal(ctx, "retro_push", args.get("summary"), [item])


TOOLS = [
    Tool(
        ToolSpec(
            "list_commits",
            "List the user's own GitHub commits between two dates (inclusive, max 31 days).",
            RANGE,
        ),
        _list_commits,
        ("github",),
        ("커밋을 확인하고 있어요", "Checking your commits"),
        unattended=False,  # 결과 전부가 외부 데이터(커밋 메시지)
    ),
    Tool(
        ToolSpec(
            "propose_retro_push",
            "Propose committing one retrospective, as it is saved now, to the user's GitHub "
            "repository. Only when the user asked for it. It cannot be undone, and if the "
            "repository is public anyone can read it.",
            {
                "type": "object",
                "properties": {
                    "summary": SUMMARY,
                    "date": DATE,
                    "type": {"type": "string", "enum": ["daily", "weekly", "monthly", "yearly"]},
                },
                "required": ["summary", "date", "type"],
            },
        ),
        _propose_retro_push,
        ("retro", "github"),
        unattended=False,  # 밖으로 내보내는 일은 사용자가 직접 청할 때만
        port="publish",
    ),
]
