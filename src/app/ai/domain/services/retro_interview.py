"""회고 인터뷰 — 회고를 쓰거나 고치기 전에 사용자에게 묻는 질문의 규칙(순수 함수).

질문은 답 메시지 `context.interview`, 사용자의 대답은 다음 메시지 `context.retroInterview` 에 남는다
(새 테이블 없음). 대답은 카드로도, 그냥 채팅 글로도 할 수 있고 건너뛸 수도 있다.

    interview = {id, round, retros: [{date, type, mode}], questions: [
        {id, date, type, section, question, kind: text|choice|scale, options}]}
    retroInterview = {id, answers: {질문 id: 글|숫자}, skip: bool}
"""

import re
from datetime import date
from typing import Any

from app.ai.domain.models.conversation import ChatMessage

RETRO_TYPES = ("daily", "weekly")
QUESTION_KINDS = ("text", "choice", "scale")
MAX_RETROS = 7
MAX_PER_RETRO = 4
MAX_QUESTIONS = 6  # 한 번에 묻는 질문 — 여러 날이어도 이 안에서
MAX_FOLLOW_UP = 2  # 다시 묻기는 한 번, 이만큼만
MAX_ROUNDS = 2
MAX_OPTIONS = 5
SCALE = (1, 5)
_EDIT_TOOL = "propose_retro_edit"
# 회고 얘기가 이어지는지 볼 때 — 실패한 호출도 그 얘기를 하던 것이다. 할 일·일정 조회는 다른
# 부탁에서도 늘 쓰므로 넣지 않는다.
_RETRO_TOOLS = {
    "read_retro",
    "list_retros",
    "search_retros",
    "get_retro_template",
    "list_commits",
    "ask_retro_questions",
    "propose_retro_draft",
    _EDIT_TOOL,
}

# 채팅 글로 건너뛰기를 말했는지 — 모델이 인용했더라도 서버가 메시지 전체를 다시 본다. "바로 써줘"
# 처럼 보통의 부탁에도 쓰는 말은 넣지 않는다(회고는 항상 먼저 묻는다).
_SKIP_RE = re.compile(
    # 첫머리의 건너뛰기 — "수요일은 건너뛰고 써줘" 는 질문 얘기가 아니다
    r"^\W*(?:(?:그냥|이번엔|이번에는|전부|모두|다)\s*)?(?:건너\s*뛰|건너\s*뛸|스킵|생략)"
    r"|(?:질문|인터뷰)(?:은|는|을|를|도)?\s*(?:다\s*|전부\s*|그냥\s*)?(?:건너\s*뛰|건너\s*뛸|스킵|생략|빼)"
    r"|(?:질문|인터뷰)\s*없이(?!는)"
    r"|(?:질문|인터뷰)(?:은|는|을|를|도)?\s*(?:하지\s*(?:말|마|않)|안\s*(?:하|해)|필요\s*없|됐)"
    r"|(?:묻지|물어보지)\s*(?:도\s*)?(?:말|마|않)|안\s*(?:묻|물어)"
    r"|^\W*(?:(?:just|please)\s+)?skip(?:\s+(?:it|this|that|them|all|ahead))?\s*(?:[,.!]|and\b|$)"
    r"|\bskip\s+(?:all\s+)?(?:the\s+|these\s+|your\s+)?(?:questions?|interview)\b"
    r"|\b(?:no|without)\s+(?:any\s+|the\s+)?(?:questions?|interview|asking)\b"
    r"|\b(?:don'?t|do\s+not)\s+ask\b",
    re.I,
)
# 건너뛰자는 말이 있어도 이 중 하나면 아니라고 본다 — 되묻기·불평("왜 질문 안 해?"), 물어 달라는
# 부탁, "건너뛰지 말고". 헷갈리면 묻는 쪽이 안전하다(건너뛰기 버튼이 늘 있다).
_NOT_SKIP_RE = re.compile(
    r"[?？]|왜(?!냐)|물어\s*(?:봐\s*(?:줘|주)|보고|줘)|(?:질문|인터뷰)\s*(?:도\s*)?해\s*(?:줘|주)|해줬|않아서"
    r"|(?:건너\s*뛰|스킵|생략|빼|빠뜨리)\S{0,2}\s*(?:하|먹)?(?:지|면)\s*(?:도|는)?\s*(?:말|마|않|안)"
    r"|(?:건너\s*뛰기|스킵|생략)\s*(?:은|는|을)?\s*(?:없이|금지)|없이\S*\s*\S{1,6}지\s*(?:말|마|않)"
    r"|\b(?:don'?t|do\s+not|never|not|without)\s+(?:\w+\s+){0,2}skip",
    re.I,
)

_TEXT = {
    "ko": {
        "intro": "회고를 쓰기 전에 몇 가지만 여쭤볼게요.",
        "follow_up": "조금만 더 여쭤볼게요.",
        "skip": "답하고 싶은 것만 답해 주세요. '건너뛰기'라고 하면 기록만으로 초안을 만들게요.",
        "scale": "1~5점",
        "daily": "일간 회고",
        "weekly": "주간 회고",
    },
    "en": {
        "intro": "A few questions before I write your retrospective.",
        "follow_up": "Just a little more.",
        "skip": "Answer only what you like. Say 'skip' and I'll draft from your records alone.",
        "scale": "1-5",
        "daily": "daily retrospective",
        "weekly": "weekly retrospective",
    },
}


def compose_text(interview: dict[str, Any], lang: str) -> str:
    """질문을 채팅 글로 — 카드를 못 그리는 화면과 다음 차례의 대화 기록이 읽는다."""
    t = _TEXT.get(lang, _TEXT["en"])
    lines = [t["intro"] if interview["round"] == 1 else t["follow_up"]]
    group = None
    for n, q in enumerate(interview["questions"], start=1):
        if group != (q["date"], q["type"]):
            group = (q["date"], q["type"])
            lines += ["", f"**{q['date']} {t[q['type']]}**", ""]
        hint = ""
        if q["kind"] == "scale":
            hint = f" ({t['scale']})"
        elif q["options"]:
            hint = f" ({' / '.join(q['options'])})"
        lines.append(f"{n}. {q['question']}{hint}")
    return "\n".join([*lines, "", t["skip"]])


def interview_of(message: ChatMessage) -> dict[str, Any] | None:
    value = (message.context or {}).get("interview") if message.role == "assistant" else None
    return value if isinstance(value, dict) else None


def reply_of(message: ChatMessage) -> dict[str, Any] | None:
    value = (message.context or {}).get("retroInterview") if message.role == "user" else None
    return value if isinstance(value, dict) else None


def _covers(found: dict[str, Any], date_key: str, retro_type: str) -> bool:
    return any(r.get("date") == date_key and r.get("type") == retro_type for r in found["retros"])


def _proposed(message: ChatMessage, target: tuple[str, str] | None = None) -> bool:
    """이 차례가 회고 제안을 만들었는지(target 을 주면 그 회고의)."""
    for call in message.tool_calls:
        if not call.get("ok") or call.get("name") not in ("propose_retro_draft", _EDIT_TOOL):
            continue
        if target is None:
            return True
        args = call.get("args") or {}
        try:
            offset = (
                date.fromisoformat(str(args.get("date"))) - date.fromisoformat(target[0])
            ).days
        except ValueError:
            continue
        # 주간은 모델이 그 주의 아무 날짜나 보낼 수 있다(target 은 주 시작일).
        if (args.get("type") or "daily") == target[1] and (
            offset == 0 or (target[1] == "weekly" and 0 <= offset < 7)
        ):
            return True
    return False


def open_rounds(history: list[ChatMessage], date_key: str, retro_type: str) -> int:
    """이 회고에 대해 **지금도 유효한** 인터뷰에서 물은 횟수. 0 이면 먼저 물어야 한다.

    - 카드로 대답(건너뛰기 포함)했으면 제안할 때까지 유효하다. 채팅 글로 이어 갔으면 그 글이
      대답인지 알 수 없으니, 회고 얘기가 아닌 차례가 한 번이라도 끝나면 닫는다(질문을 무시하고 다른
      일을 한 뒤의 부탁).
    - 제안한 뒤에는 그 회고 얘기가 이어지는 동안("더 짧게") 다시 묻지 않는다. 회고가 아닌 일을
      한 차례(다른 도구만 썼거나, 회고 작성·수정이 아닌 제안을 했음)가 끝나면 닫힌다 — 되묻거나
      고마워하는 말뿐인 차례는 넘어간다. 글로 건너뛰고 받은 제안도 같다. 예약 실행처럼 묻지도
      건너뛰지도 않은 제안은 열지 않는다.
    """
    rounds = 0
    interview_id: Any = None
    answered = proposed = False
    for n, m in enumerate(history):
        if m.role == "user":
            reply = reply_of(m)
            answered = answered or bool(rounds and reply and reply.get("id") == interview_id)
            continue
        found = interview_of(m)
        if found is not None and _covers(found, date_key, retro_type):
            rounds, interview_id, answered = rounds + 1, found.get("id"), False
            proposed = False
        elif _proposed(m, (date_key, retro_type)):
            # 고칠 때 한 번은 더 물을 수 있게 횟수는 1 로 되돌린다.
            rounds, answered = int(rounds > 0 or _skipped_in_text(history[:n], m)), False
            proposed = True
        elif proposed:
            used = {call.get("name") for call in m.tool_calls}
            other = any(str(name).startswith("propose_") for name in used - _RETRO_TOOLS)
            if other or (used and not used & _RETRO_TOOLS):
                rounds = 0
        elif not (
            answered or found is not None or _proposed(m) or (m.context or {}).get("error")
        ):
            rounds = 0
    return rounds


def _last_user(history: list[ChatMessage]) -> ChatMessage | None:
    return next((m for m in reversed(history) if m.role == "user"), None)


def _skipped_in_text(before: list[ChatMessage], message: ChatMessage) -> bool:
    """이 차례의 회고 제안이 건너뛰자는 말로 만들어졌는지 — 서버가 받아들인 인용을 다시 본다."""
    return any(
        call.get("ok") and skip_said(before, str((call.get("args") or {}).get("skip_quote") or ""))
        for call in message.tool_calls
    )


def answering_card(history: list[ChatMessage]) -> bool:
    """마지막 사용자 메시지가 대화에 있는 질문 카드의 대답(건너뛰기 포함)인지."""
    last = _last_user(history)
    reply = reply_of(last) if last else None
    return reply is not None and any(
        (interview_of(m) or {}).get("id") == reply.get("id") for m in history
    )


def skip_pressed(history: list[ChatMessage]) -> bool:
    """마지막 사용자 메시지가 건너뛰기 버튼인지."""
    last = _last_user(history)
    return bool(last and (reply_of(last) or {}).get("skip") is True)


def skip_said(history: list[ChatMessage], quote: str) -> bool:
    """모델이 인용한 말이 마지막 사용자 메시지에 정말 있고, 그 메시지가 질문을 건너뛰자는 뜻인지.
    뜻은 인용이 아니라 메시지 전체로 본다 — "건너뛰지 말고" 에서 "건너뛰" 만 잘라 오지 못하게."""
    last = _last_user(history)
    said = " ".join(quote.split())
    text = " ".join(last.content.split()) if last else ""
    return bool(
        said and said in text and _SKIP_RE.search(text) and not _NOT_SKIP_RE.search(text)
    )


def with_answers(message: ChatMessage, history: list[ChatMessage]) -> str:
    """사용자 메시지 글 + 카드로 보낸 대답(질문과 짝지어) — 모델이 읽을 글."""
    reply = reply_of(message)
    if reply is None:
        return message.content
    if reply.get("skip") is True:
        note = "(The user skipped the questions: write from the records, inventing nothing.)"
        return f"{message.content}\n\n{note}"
    asked = next(
        (
            found
            for m in history
            if (found := interview_of(m)) is not None and found.get("id") == reply.get("id")
        ),
        None,
    )
    answers = reply.get("answers")
    if asked is None or not isinstance(answers, dict):
        return message.content
    lines = ["(The user's answers to your questions)"]
    for q in asked["questions"]:
        value = answers.get(q["id"])
        answer = str(value).strip() if value is not None else ""
        lines.append(
            f"- [{q['date']} {q['type']} / {q['section']}] {q['question']}\n"
            f"  → {answer or '(not answered — do not guess)'}"
        )
    return f"{message.content}\n\n" + "\n".join(lines)
