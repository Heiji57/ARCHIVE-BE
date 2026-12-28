"""회고 도구 — 읽기, 템플릿, 인터뷰(질문), 초안·수정·삭제 제안.

회고 제안은 **항상 인터뷰를 거친다**(`_require_interview`) — 모델에게 부탁하는 규칙이 아니라 서버가
대화 기록을 보고 확인한다(삭제는 묻지 않는다).
예외는 사용자가 건너뛴 때(버튼·채팅)와 예약 실행(물어볼 사람 없음)뿐이다.
"""

from datetime import date, timedelta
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
    check_retro_cap,
    check_shift,
    date_arg,
    items_arg,
    proposal_schema,
    range_arg,
    save_proposal,
)
from app.ai.domain.models.agent import ToolSpec
from app.ai.domain.services import retro_interview as interview
from app.ai.domain.services.retro_template import (
    UnknownHeadingError,
    fill_template,
    merge_sections,
    parse,
)
from app.ai.domain.services.untrusted import (
    EXTERNAL_SOURCES,
    clean_block,
    clean_edit,
    clean_field,
    clean_output,
    introduces_markup,
)
from app.shared.domain.utils.id import generate_id
from app.shared.domain.utils.period import week_start_of

# 한 번에 읽히는 본문. 이보다 긴 회고는 모델이 다 보지 못하므로 수정 제안도 만들지 않는다.
MAX_BODY_CHARS = 8000
_MAX_TEMPLATE_CHARS = 4000
_BROKEN_TAG = "a section body is too long or has an unclosed HTML tag — send plain Markdown"

_TYPE = {"type": "string", "enum": list(interview.RETRO_TYPES)}
_ONE = {"type": "object", "properties": {"date": DATE, "type": _TYPE}, "required": ["date", "type"]}


def _check_new_date(ctx: AgentContext, day: date) -> None:
    """오염된 차례에서 먼 **앞날**의 회고는 거절한다. 지난 날은 괜찮다 — 비어 있는 날에만 만들고,
    오래된 날의 회고를 커밋으로 쓰는 것이 본 용도다."""
    if day > ctx.today:
        check_shift(ctx, ctx.today, day)


def _source(r: dict[str, Any]) -> str:
    """회고의 출처 — 오염된 제안으로 만든 회고(`ai_tainted`)는 외부 데이터로 다룬다."""
    return str(r.get("origin") or "user")


def _visible(ctx: AgentContext, retros: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """예약 실행은 외부 데이터로 다루는 회고(ai_tainted)를 모델에 넘기지 않는다."""
    if not ctx.unattended:
        return retros
    return [r for r in retros if _source(r) not in EXTERNAL_SOURCES]


def _target(ctx: AgentContext, args: dict[str, Any]) -> tuple[date, str]:
    """(날짜, 종류) — 주간은 그 주의 시작일로 맞춘다."""
    retro_type = str(args.get("type") or "daily")
    if retro_type not in interview.RETRO_TYPES:
        raise ToolError(f"'type' must be one of {', '.join(interview.RETRO_TYPES)}")
    day = date_arg(args, "date")
    if retro_type == "weekly":
        day = week_start_of(day, ctx.settings.week_start)
    return day, retro_type


# ── 읽기 ─────────────────────────────────────────────────────────────────────


async def _search_retros(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    q = str(args.get("q") or "").strip()
    if not q:
        raise ToolError("'q' is required")
    retros = _visible(ctx, await ctx.retros.search(ctx.user_id, q, limit=10))
    return {
        "note": UNTRUSTED_NOTE,
        "retros": [
            {
                "id": r.get("id"),
                "date": r.get("date"),
                "type": r.get("type"),
                "source": (src := _source(r)),
                "title": clean_field(r.get("title"), src, ctx.scan, 100),
                "excerpt": clean_field(r.get("excerpt"), src, ctx.scan, 1000),
            }
            for r in retros
        ],
    }


async def _list_retros(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    start, end = range_arg(args)
    retros = await ctx.retros.list_range(ctx.user_id, start, end)
    daily = {r["date"] for r in retros if r.get("type") == "daily"}
    last = min(end, ctx.today)
    empty = [
        d.isoformat()
        for i in range((last - start).days + 1)
        if (d := start + timedelta(days=i)).isoformat() not in daily
    ]
    out = capped(
        "retros",
        [
            {
                "id": r["id"],
                "source": (src := _source(r)),
                "date": r["date"],
                "type": r["type"],
                "title": clean_field(r.get("title"), src, ctx.scan, 100),
                "folder_id": r.get("folder_id"),
            }
            for r in _visible(ctx, retros)
        ],
    )
    # 빈 날은 숨긴 회고까지 보고 센다 — 있는 회고를 '비었다' 고 해 덮어쓰려 하지 않게.
    out["days_without_daily"] = empty
    return out


async def _read_retro(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    day, retro_type = _target(ctx, args)
    found = await ctx.retros.find(ctx.user_id, day.isoformat(), retro_type)
    if found is None or not _visible(ctx, [found]):
        return {"date": day.isoformat(), "type": retro_type, "exists": False}
    src = _source(found)
    return {
        "note": UNTRUSTED_NOTE,
        "exists": True,
        "id": found["id"],
        "date": day.isoformat(),
        "type": retro_type,
        "source": src,
        "title": clean_field(found.get("title"), src, ctx.scan, 100),
        "text": clean_block(found["content"], src, ctx.scan, MAX_BODY_CHARS),
        "truncated": len(found["content"]) > MAX_BODY_CHARS,
    }


async def _get_retro_template(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    retro_type = str(args.get("type") or "daily")
    if retro_type not in interview.RETRO_TYPES:
        raise ToolError(f"'type' must be one of {', '.join(interview.RETRO_TYPES)}")
    template = await ctx.retros.get_template(ctx.user_id, retro_type)
    return {
        "type": retro_type,
        "headings": [clean_field(h, "user", ctx.scan, 200) for h in parse(template).headings],
        "template": clean_block(template, "user", ctx.scan, _MAX_TEMPLATE_CHARS),
    }


# ── 인터뷰 ────────────────────────────────────────────────────────────────────


def _question(ctx: AgentContext, n: int, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ToolError("'questions' must be a list of objects")
    day, retro_type = _target(ctx, raw)

    def text(value: Any, limit: int) -> str:
        cleaned, _ = clean_output(str(value or ""), tainted=ctx.restricted, limit=limit)
        return " ".join(cleaned.split())

    question = text(raw.get("question"), 300)
    section = text(raw.get("section"), 100).lstrip("# ")
    if not question or not section:
        raise ToolError("each question needs 'question' and 'section'")
    kind = str(raw.get("kind") or "text")
    if kind not in interview.QUESTION_KINDS:
        raise ToolError(f"'kind' must be one of {', '.join(interview.QUESTION_KINDS)}")
    options: list[str] = []
    if kind == "choice":
        given = raw.get("options")
        options = [o for v in (given if isinstance(given, list) else []) if (o := text(v, 60))]
        options = list(dict.fromkeys(options))
        if not 2 <= len(options) <= interview.MAX_OPTIONS:
            raise ToolError(f"a choice question needs 2..{interview.MAX_OPTIONS} options")
    return {
        "id": f"q{n}",
        "date": day.isoformat(),
        "type": retro_type,
        "section": section,
        "question": question,
        "kind": kind,
        "options": options,
    }


async def _ask_retro_questions(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    if ctx.interview is not None:
        raise ToolError("questions were already asked in this turn")
    if interview.skip_pressed(ctx.history):
        raise ToolError("the user skipped the questions — propose now from the records")
    raw = args.get("questions")
    if not isinstance(raw, list) or not raw:
        raise ToolError("'questions' must be a non-empty list")
    if len(raw) > interview.MAX_QUESTIONS:
        raise ToolError(f"at most {interview.MAX_QUESTIONS} questions in total")
    questions = [_question(ctx, n, q) for n, q in enumerate(raw, start=1)]
    # 질문을 회고별로 모은다 — 여러 날을 섞어 물어도 카드·글은 날짜별로.
    targets = list(dict.fromkeys((q["date"], q["type"]) for q in questions))
    # 질문이 없는 날도 함께 쓸 수 있게 — 여러 날이면 질문이 모자란다.
    extra = args.get("also_covers")
    for r in extra if isinstance(extra, list) else []:
        if not isinstance(r, dict):
            raise ToolError("'also_covers' must be a list of {date, type}")
        day, retro_type = _target(ctx, r)
        if (day.isoformat(), retro_type) not in targets:
            targets.append((day.isoformat(), retro_type))
    if len(targets) > interview.MAX_RETROS:
        raise ToolError(f"at most {interview.MAX_RETROS} retrospectives at once")
    questions.sort(key=lambda q: targets.index((q["date"], q["type"])))
    retros = []
    rounds = []
    for day_key, retro_type in targets:
        exists = await ctx.retros.find(ctx.user_id, day_key, retro_type) is not None
        if not exists:
            # 초안에서 거절될 날짜는 묻기 전에 — 사용자가 다 답한 뒤에 못 만든다고 하지 않게.
            _check_new_date(ctx, date.fromisoformat(day_key))
        rounds.append(interview.open_rounds(ctx.history, day_key, retro_type))
        retros.append({"date": day_key, "type": retro_type, "mode": "edit" if exists else "create"})
    # 처음 묻는 회고가 하나라도 있으면 새 인터뷰다 — 앞서 물은 날이 섞여도 추가 질문 한도를 쓰지 않는다.
    asked = min(rounds)
    if max(rounds) >= interview.MAX_ROUNDS:
        raise ToolError("already asked enough — propose now with what you know")
    if asked and len(questions) > interview.MAX_FOLLOW_UP:
        raise ToolError(f"a follow-up may have at most {interview.MAX_FOLLOW_UP} questions")
    for day_key, retro_type in targets:
        if sum(q["date"] == day_key and q["type"] == retro_type for q in questions) > (
            interview.MAX_PER_RETRO
        ):
            raise ToolError(f"at most {interview.MAX_PER_RETRO} questions per retrospective")
    ctx.interview = {
        "id": generate_id("intv"),
        "round": asked + 1,
        "retros": retros,
        "questions": [{**q, "id": f"q{n}"} for n, q in enumerate(questions, start=1)],
    }
    await ctx.sink.emit({"type": "questions", "interview": ctx.interview})
    return {"status": "waiting_for_user_answers"}


def _require_interview(
    ctx: AgentContext, day: date, retro_type: str, args: dict[str, Any]
) -> None:
    if (
        ctx.unattended  # 물어볼 사람이 없다
        or interview.skip_pressed(ctx.history)
        or interview.open_rounds(ctx.history, day.isoformat(), retro_type)
        or interview.skip_said(ctx.history, str(args.get("skip_quote") or ""))
    ):
        return
    raise ToolError(
        f"ask the user first: call ask_retro_questions for {day.isoformat()} ({retro_type}). Only "
        "if the user's latest message itself asks to skip questions, pass those exact words as "
        "'skip_quote'"
    )


# ── 제안 ─────────────────────────────────────────────────────────────────────


def _sections(
    ctx: AgentContext, args: dict[str, Any], before: str | None = None
) -> list[tuple[str, str]]:
    """모델이 보낸 섹션. before(고치기 전 글)를 주면 거기 있던 줄·링크는 원문 그대로 둔다."""
    raw = args.get("sections")
    if not isinstance(raw, list) or not all(isinstance(s, dict) for s in raw):
        raise ToolError("'sections' must be a list of {heading, body}")
    out = []
    for s in raw:
        text = str(s.get("body") or "")
        if before is None:
            body, _ = clean_output(text, tainted=ctx.restricted)
        else:
            try:
                body = clean_edit(text, before, tainted=ctx.restricted)
            except ValueError as e:
                raise ToolError(_BROKEN_TAG) from e
        if body:
            out.append((str(s.get("heading") or ""), body))
    if not out:
        raise ToolError("'sections' needs at least one section with a body")
    return out


def _unknown(ctx: AgentContext, e: UnknownHeadingError, source: str) -> ToolError:
    # 제목도 회고의 글이다 — 다른 도구 결과처럼 출처를 남기고 지시문은 가린다.
    valid = [clean_field(h, source, ctx.scan, 200) for h in e.valid]
    return ToolError(f"unknown heading {e.heading!r}; use exactly one of: {valid}")


async def _propose_retro_draft(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    # 오염된 차례(외부 데이터를 읽음·물려받음·예약 실행)도 초안을 만들 수 있다. 대신 다른 제안처럼
    # 차례 전체 한도 안이고, 제안은 provenance.tainted 라 적용에 확인이 필요하며(커밋만 읽었으면
    # 빼 준다), 적용해 만든 회고는 출처가 남아 이후 차례가 '내 글' 로 읽지 않는다(세탁 방지).
    check_retro_cap(ctx)
    day, retro_type = _target(ctx, args)
    _check_new_date(ctx, day)
    exists = await ctx.retros.find(ctx.user_id, day.isoformat(), retro_type) is not None
    _require_interview(ctx, day, retro_type, args)
    if exists:
        raise ToolError(
            f"a {retro_type} retrospective already exists for {day.isoformat()} — read it with "
            "read_retro and use propose_retro_edit"
        )
    template = await ctx.retros.get_template(ctx.user_id, retro_type)
    try:
        content = fill_template(template, _sections(ctx, args), ctx.lang)
    except UnknownHeadingError as e:
        raise _unknown(ctx, e, "user") from e
    if introduces_markup(content, template):
        raise ToolError(_BROKEN_TAG)
    item: dict[str, Any] = {
        "key": "i1",
        "todoId": None,
        "title": day.isoformat(),
        "before": None,
        "after": {"date_key": day.isoformat(), "retro_type": retro_type, "content": content},
        "clash": [],
    }
    return await save_proposal(ctx, "retro_draft", args.get("summary"), [item])


async def _propose_retro_edit(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    check_retro_cap(ctx)
    day, retro_type = _target(ctx, args)
    _require_interview(ctx, day, retro_type, args)
    found = await ctx.retros.find(ctx.user_id, day.isoformat(), retro_type)
    if found is None or not _visible(ctx, [found]):
        raise ToolError(
            f"no {retro_type} retrospective for {day.isoformat()} — use propose_retro_draft"
        )
    # 모델이 읽지 않고 고치더라도 외부 데이터로 만든 회고면 그 출처를 따른다.
    ctx.scan.sources.add(_source(found))
    before = found["content"]
    if len(before) > MAX_BODY_CHARS:
        raise ToolError("this retrospective is too long to edit here — tell the user")
    filled = _sections(ctx, args, before)
    template = await ctx.retros.get_template(ctx.user_id, retro_type)
    try:
        content = merge_sections(before, filled, template)
    except UnknownHeadingError as e:
        raise _unknown(ctx, e, _source(found)) from e
    if introduces_markup(content, f"{before}\n{template}"):
        raise ToolError(_BROKEN_TAG)
    if content == before:
        raise ToolError("nothing changes")
    base = {"date_key": found["date"], "retro_type": retro_type}
    item = {
        "key": "i1",
        "todoId": None,
        "entryId": found["id"],
        "title": found.get("title") or day.isoformat(),
        "before": {**base, "content": before},
        "after": {**base, "content": content, "sections": [h.lstrip("# ") for h, _ in filled]},
        "clash": [],
    }
    return await save_proposal(ctx, "retro_edit", args.get("summary"), [item])


async def _propose_retro_deletes(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for n, raw in enumerate(items_arg(ctx, args), start=1):
        retro_id = str(raw.get("retro_id") or "")
        found = await ctx.retros.get(ctx.user_id, retro_id)
        if found is None:
            raise ToolError(
                f"unknown retrospective {retro_id!r} — use ids from list_retros. AI summaries "
                "cannot be deleted"
            )
        if any(i["entryId"] == retro_id for i in items):
            raise ToolError(f"{retro_id} appears twice")
        items.append(
            {
                "key": f"i{n}",
                "todoId": None,
                "entryId": retro_id,
                "title": found.get("title") or found["date"],
                "before": {
                    "date_key": found["date"],
                    "retro_type": found["type"],
                    "content": found["content"],
                },
                "after": None,
                "clash": [],
            }
        )
    return await save_proposal(ctx, "retro_delete", args.get("summary"), items)


_WRITING = (
    "Write each section concretely: 2-5 items with the real names of todos, events, commits and "
    "numbers from that date, joined with what the user answered (keep their wording). Never invent "
    "events, feelings or lessons: leave out a section you know nothing about. "
)
_SECTIONS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "heading": {"type": "string", "description": "Exact heading, without #"},
            "body": {"type": "string", "description": "Markdown body, no headings"},
        },
        "required": ["heading", "body"],
    },
}
_SKIP = {
    "type": "string",
    "description": "Only if the user's latest message asks to skip questions: those exact words",
}


def _proposal(sections: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "summary": SUMMARY,
            "date": DATE,
            "type": _TYPE,
            "sections": sections,
            "skip_quote": _SKIP,
        },
        "required": ["summary", "date", "type", "sections"],
    }


TOOLS = [
    Tool(
        ToolSpec(
            "search_retros",
            "Full-text search over the user's retrospectives (all types) by words in their text. "
            "Not for checking which dates have a retrospective — use list_retros for that.",
            {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
        ),
        _search_retros,
        ("retro",),
        ("회고를 찾고 있어요", "Searching your retrospectives"),
    ),
    Tool(
        ToolSpec(
            "list_retros",
            "List the user's retrospectives between two dates (inclusive, max 31 days), with "
            "`days_without_daily`: the dates in the range (up to today) that have no daily "
            "retrospective yet. Use this to find empty days.",
            RANGE,
        ),
        _list_retros,
        ("retro",),
        ("회고를 확인하고 있어요", "Checking your retrospectives"),
    ),
    Tool(
        ToolSpec(
            "read_retro",
            "Read the full text of one daily or weekly retrospective the user wrote. For weekly, "
            "any date in that week works.",
            _ONE,
        ),
        _read_retro,
        ("retro",),
        ("회고를 읽고 있어요", "Reading your retrospective"),
    ),
    Tool(
        ToolSpec(
            "get_retro_template",
            "Get the template (headings) the user writes daily or weekly retrospectives with.",
            {"type": "object", "properties": {"type": _TYPE}, "required": ["type"]},
        ),
        _get_retro_template,
        ("retro",),
        ("회고 템플릿을 확인하고 있어요", "Checking your template"),
    ),
    Tool(
        ToolSpec(
            "ask_retro_questions",
            "Interview the user before writing or editing retrospectives. REQUIRED before "
            "propose_retro_draft/propose_retro_edit. Ends your turn; the user answers or skips. "
            "First read the records and the template, then ask only what they cannot tell you: "
            "why it mattered, what was hard, what was learned, how it felt, what is next. Name the "
            "actual todo/event/commit in the question. One thing per question, no leading "
            "questions, at most one question per section. "
            f"Up to {interview.MAX_PER_RETRO} per retrospective and {interview.MAX_QUESTIONS} in "
            "total; for several dates pick the most eventful ones and list the rest in "
            "also_covers. Ask a follow-up only once, only if an answer was too vague to use "
            f"(up to {interview.MAX_FOLLOW_UP}).",
            {
                "type": "object",
                "properties": {
                    "questions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "date": DATE,
                                "type": _TYPE,
                                "section": {"type": "string", "description": "Template heading"},
                                "question": {"type": "string"},
                                "kind": {
                                    "type": "string",
                                    "enum": list(interview.QUESTION_KINDS),
                                    "description": "scale = 1 to 5",
                                },
                                "options": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "For kind=choice: 2-5 likely answers",
                                },
                            },
                            "required": ["date", "type", "section", "question", "kind"],
                        },
                    },
                    "also_covers": {
                        "type": "array",
                        "items": _ONE,
                        "description": "Other retrospectives you will write without questions",
                    },
                },
                "required": ["questions"],
            },
        ),
        _ask_retro_questions,
        ("retro",),
        ("여쭤볼 것을 정리하고 있어요", "Preparing a few questions"),
        unattended=False,
    ),
    Tool(
        ToolSpec(
            "propose_retro_draft",
            "Propose a NEW daily or weekly retrospective for one date (weekly: any date in that "
            "week). Call ask_retro_questions first. For several dates, call it once per date, all "
            "in the same step. The server lays your sections out in the user's template; "
            f"use its headings. {_WRITING}",
            _proposal(_SECTIONS),
        ),
        _propose_retro_draft,
        ("retro",),
    ),
    Tool(
        ToolSpec(
            "propose_retro_edit",
            "Propose changes to an EXISTING retrospective. Call read_retro and ask_retro_questions "
            "first (no questions when adjusting the one you just proposed). Send only the sections "
            "that change, each with its full new body (keep what the user wrote unless they asked "
            f"to change it); the rest stays untouched. {_WRITING}"
            "If the text has no headings, send one section with an empty heading and all text.",
            _proposal(_SECTIONS),
        ),
        _propose_retro_edit,
        ("retro",),
    ),
    Tool(
        ToolSpec(
            "propose_retro_deletes",
            "Propose moving retrospectives to the trash (restorable for 30 days). Only when the "
            "user asked to delete. No questions needed.",
            proposal_schema(
                {"retro_id": {"type": "string", "description": "id from list/search_retros"}},
                ["retro_id"],
            ),
        ),
        _propose_retro_deletes,
        ("retro",),
        unattended=False,
    ),
]
