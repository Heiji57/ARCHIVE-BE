"""도구 등록부 — 모듈별 파일의 `TOOLS` 를 모은다. 새 도구는 그 모듈 파일에만 더하면 된다."""

from typing import Any

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools import (
    calendar,
    commit,
    folder,
    notification,
    retro,
    settings,
    summary,
    tag,
    todo,
    topic,
)
from app.ai.application.services.tools.base import Tool, ToolError
from app.ai.domain.models.agent import ToolCall
from app.ai.domain.services.retro_interview import answering_card

REGISTRY: dict[str, Tool] = {
    tool.spec.name: tool
    for module in (
        todo,
        tag,
        commit,
        retro,
        summary,
        topic,
        folder,
        calendar,
        notification,
        settings,
    )
    for tool in module.TOOLS
}


# 질문 카드에 답한 차례에 필요한 도구 — 할 일이 회고 쓰기로 정해져 있다. 도구 설명은 모델을
# 부를 때마다 다시 보내므로 줄이면 토큰이 덜 들고, 엉뚱한 도구를 고를 일도 없다.
RETRO_TURN = frozenset(
    {
        "list_todos",
        "search_todos",
        "list_events",
        "list_commits",
        "list_retros",
        "read_retro",
        "get_retro_template",
        "ask_retro_questions",
        "propose_retro_draft",
        "propose_retro_edit",
    }
)


def available(ctx: AgentContext) -> dict[str, Tool]:
    """이 차례에 모델에게 넘기는 도구 — 켠 출처, 붙은 모듈, 예약 실행인지, 카드에 답했는지."""
    focused = answering_card(ctx.history)
    return {
        name: tool
        for name, tool in REGISTRY.items()
        if set(tool.sources) <= ctx.enabled_sources
        and (
            (tool.unattended or not ctx.unattended)
            if ctx.allowed_tools is None
            else name in ctx.allowed_tools
        )
        and (tool.port is None or getattr(ctx.workspace, tool.port) is not None)
        and (not focused or name in RETRO_TURN)
    }


async def execute(ctx: AgentContext, call: ToolCall, offered: set[str]) -> dict[str, Any]:
    """도구 하나. 모델이 잘못 부른 경우(없는 도구, 꺼진 출처, 잘못된 인자)는 오류를 결과로 돌려준다
    — 모델이 고쳐 다시 부를 수 있게. 예외로 차례 전체를 깨지 않는다."""
    tool = REGISTRY.get(call.name)
    if tool is None:
        return {
            "error": f"unknown tool {call.name}; available tools: {', '.join(sorted(offered))}"
        }
    if not set(tool.sources) <= ctx.enabled_sources:
        return {"error": f"tool {call.name} is disabled by the user (AI_TOOL_DISABLED)"}
    if call.name not in offered:
        # 넘기지 않은 도구(예약 실행의 list_commits 등)를 모델이 불러도 실행하지 않는다.
        return {"error": f"tool {call.name} is not available in this turn"}
    try:
        return await tool.handler(ctx, call.args)
    except ToolError as e:
        return {"error": str(e)}
    except (TypeError, AttributeError, ValueError) as e:
        # 모양이 틀린 인자(items 가 문자열 등) — 차례를 깨지 않고 모델이 고쳐 부르게.
        return {"error": f"invalid arguments: {type(e).__name__}"}
