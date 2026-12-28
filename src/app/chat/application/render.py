"""메시지 만들기. 남이 쓸 수 있는 글은 모두 `messenger.escape` 를 거친다."""

import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.ai.domain.services.retro_template import PLACEHOLDER
from app.chat.application.dtos.message import Button, OutMessage

Escape = Callable[[str], str]

MAX_TEXT = 1900  # 메신저 한도(2000)보다 조금 작게
MAX_TITLE = 100
MAX_DRAFT = 900
MAX_ITEMS = 20
MAX_REMINDERS = 20


def cut(text: str, limit: int) -> tuple[str, bool]:
    return (text, False) if len(text) <= limit else (text[: limit - 1].rstrip("\\") + "…", True)


def line(text: str, escape: Escape, limit: int = MAX_TITLE) -> tuple[str, bool]:
    """한 줄로 만들어 escape 한 뒤 자른다."""
    return cut(escape(" ".join(text.split())), limit)


def clock(at: datetime, tz: ZoneInfo) -> str:
    return at.astimezone(tz).strftime("%H:%M")


def span(start: datetime, end: datetime | None, tz: ZoneInfo) -> str:
    return f"{clock(start, tz)}–{clock(end, tz)}" if end else clock(start, tz)


def schedule_message(
    delivery_id: str, payload: dict[str, Any], t: dict[str, str], escape: Escape
) -> OutMessage:
    """payload: {minutes, when, todos: [{title, done}]}."""
    head = t["in_minutes"].format(n=payload["minutes"]) if payload["minutes"] > 0 else t["now"]
    lines = [f"**{head}** · {payload['when']}"]
    buttons: list[Button] = []
    many = len(payload["todos"]) > 1
    for i, todo in enumerate(payload["todos"]):
        title, _ = line(todo["title"], escape, 70)
        number = f"{i + 1}. " if many else ""
        done = todo.get("done")
        lines.append(number + (t["done_line"].format(title=title) if done else title))
        label = t["undo"] if done else t["done_button"]
        buttons.append(
            Button(
                f"{label} {i + 1}" if many else label,
                "undone" if done else "done",
                "secondary" if done else "success",
                index=i,
            )
        )
    return OutMessage(cut("\n".join(lines), MAX_TEXT)[0], buttons, delivery_id)


def free_slot_message(
    delivery_id: str, payload: dict[str, Any], t: dict[str, str], escape: Escape
) -> OutMessage:
    """payload: {until, title, when, overdue}."""
    title, _ = line(payload["title"], escape)
    body = f"{title} · {payload['when']}" if payload.get("when") else title
    return OutMessage(
        f"{t['free_header'].format(until=payload['until'])}\n{body}",
        [
            Button(t["to_today" if payload["overdue"] else "schedule_here"], "slot", "primary"),
            Button(t["other"], "other"),
            Button(t["skip"], "skip"),
        ],
        delivery_id,
    )


def short_date(day: date) -> str:
    return f"{day.month}/{day.day}"


def date_label(day: str, target: date, t: dict[str, str], today: date) -> str:
    """'내일' 은 대상 날짜가 아직 오늘일 때만 — 자정을 넘겨 보내면 날짜로 쓴다."""
    d = date.fromisoformat(day)
    tomorrow = today <= target and d == target + timedelta(days=1)
    return t["tomorrow"] if tomorrow else short_date(d)


def proposal_line(
    kind: str,
    item: dict[str, Any],
    target: date,
    tz: ZoneInfo,
    t: dict[str, str],
    escape: Escape,
    today: date,
) -> tuple[str, bool]:
    """할 일 제안 한 줄과 잘렸는지."""
    after = item["after"]
    title, cut_off = line(item["title"], escape)
    when = date_label(after["date_key"], target, t, today)
    if after.get("start_time"):
        end = datetime.fromisoformat(after["end_time"]) if after.get("end_time") else None
        when += " " + span(datetime.fromisoformat(after["start_time"]), end, tz)
    if kind == "move":
        when = f"{date_label(item['before']['date_key'], target, t, today)} → {when}"
    return f"{title} · {when}", cut_off


_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^[-*+]\s+(\[[ xX]\]\s+)?")
_FENCE = re.compile(r"^(```|~~~)")
_CODE = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")
# 낱말 앞에서 열고 낱말 밖에서 닫는 `**굵게**` 만. `__init__`·`a**b**c`·`src/**` 의 기호는 글자다.
_BOLD = re.compile(r"(?<!\S)\*\*(?=[^\s*/])(.+?)(?<=[^\s*/])\*\*(?![A-Za-z0-9_*/])")


def _plain(text: str) -> str:
    """굵게 표시와 코드 표시를 벗긴다 — 백틱 안의 글자는 그대로."""
    codes: list[str] = []

    def keep(match: re.Match[str]) -> str:
        codes.append(match[2])
        return f"\0{len(codes) - 1}\0"

    text = _BOLD.sub(r"\1", _CODE.sub(keep, text.replace("\0", "")))
    return re.sub("\0(\\d+)\0", lambda m: codes[int(m[1])], text)


def quote(content: str, escape: Escape) -> tuple[str, bool]:
    """초안 인용 — 제목은 굵게, 목록은 점으로, 빈 칸 안내와 빈 제목은 뺀다. 글은 모두 escape."""
    rows: list[tuple[int, str]] = []  # (제목 수준, 글) — 본문은 0
    fenced = False
    for raw in content.strip().split("\n"):
        text = raw.strip()
        if _FENCE.match(text):
            fenced = not fenced
            continue
        if fenced:  # 코드 블록 안은 손대지 않는다
            if text:
                rows.append((0, raw.rstrip()))
            continue
        if not text or text in PLACEHOLDER.values():
            continue
        heading = _HEADING.match(text)
        if heading:
            rows.append((len(heading[1]), _plain(heading[2]).strip()))
        else:
            rows.append((0, _plain(_BULLET.sub("• ", text))))
    lines: list[str] = []
    for i, (level, text) in enumerate(rows):
        if not level:
            lines.append(f"> {escape(text)}")
            continue
        following = rows[i + 1][0] if i + 1 < len(rows) else 1
        if text and not 0 < following <= level:  # 아래에 내용이 있는 제목만
            lines.append(f"> **{escape(text)}**")
    return cut("\n".join(lines), MAX_DRAFT)


def retro_message(
    delivery_id: str, payload: dict[str, Any], t: dict[str, str], app_url: str
) -> OutMessage:
    """payload.body 는 만들 때 escape·자르기를 마친 본문."""
    if payload.get("items"):
        buttons = [
            Button(t["approve_all"], "all", "primary"),
            Button(t["pick"], "pick"),
            Button(t["add"], "add"),
            Button(t["skip"], "skip"),
        ]
        if payload.get("cut"):
            buttons.append(Button(t["open_app"], url=app_url))
    else:
        buttons = [Button(t["add"], "add", "primary"), Button(t["open_app"], url=app_url)]
    return OutMessage(payload["body"], buttons, delivery_id)
