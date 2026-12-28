"""중립 메시지 → Discord 모양, Discord 상호작용 → 중립 모양.

문서: https://docs.discord.com/developers/components/reference
(버튼 줄당 5, custom_id 100, label 80, select 옵션 25·값 100, modal 제목 45, content 2000),
https://docs.discord.com/developers/interactions/receiving-and-responding

`custom_id` = `chat:{동작}:{배달 id}[:{순번}]` — 사용자 id 나 내용은 싣지 않는다.
"""

import re
from typing import Any

from app.chat.application.dtos.message import Button, Interaction, Modal, OutMessage, Reply

SUPPRESS_EMBEDS = 1 << 2
EPHEMERAL = 1 << 6
MAX_CONTENT = 2000
_PREFIX = "chat"

_PING = 1
_COMPONENT = 3
_MODAL_SUBMIT = 5

_STYLE = {"primary": 1, "secondary": 2, "success": 3, "danger": 4}
_LINK_STYLE = 5
_MARKDOWN = re.compile(r"([\\`*_~|>#\[\]()<\-])")
_WWW = re.compile(r"(?i)\b(www)\.")
_INVITE = re.compile(r"(?i)\b(discord(?:app)?)\.(gg|com|me|io)\b")
_ZWSP = "\u200b"


def escape(text: str) -> str:
    """서식·마크다운 링크·멘션 표기를 글자로. 맨 주소는 자동 링크가 되지 않게 끊는다."""
    value = _MARKDOWN.sub(r"\\\1", text)
    value = value.replace("://", f":{_ZWSP}//").replace("mailto:", f"mailto{_ZWSP}:")
    value = _WWW.sub(rf"\1{_ZWSP}.", value)
    return _INVITE.sub(rf"\1{_ZWSP}.\2", value)


def _custom_id(action: str, delivery_id: str, index: int | None) -> str:
    base = f"{_PREFIX}:{action}:{delivery_id}"
    return base if index is None else f"{base}:{index}"


def _button(button: Button, delivery_id: str) -> dict[str, Any]:
    out: dict[str, Any] = {"type": 2, "label": button.label[:80]}
    if button.url is not None:
        return {**out, "style": _LINK_STYLE, "url": button.url}
    return {
        **out,
        "style": _STYLE[button.style],
        "custom_id": _custom_id(button.action, delivery_id, button.index),
    }


def _rows(message: OutMessage) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if message.select is not None:
        select = message.select
        rows.append(
            {
                "type": 1,
                "components": [
                    {
                        "type": 3,
                        "custom_id": _custom_id(select.action, message.delivery_id, None),
                        "placeholder": select.placeholder[:150],
                        "min_values": 1,
                        "max_values": len(select.options[:25]),
                        "options": [
                            {"value": value[:100], "label": label[:100]}
                            for value, label in select.options[:25]
                        ],
                    }
                ],
            }
        )
    buttons = [_button(b, message.delivery_id) for b in message.buttons[:25]]
    rows += [{"type": 1, "components": buttons[i : i + 5]} for i in range(0, len(buttons), 5)]
    return rows[:5]


def message_payload(message: OutMessage) -> dict[str, Any]:
    return {
        "content": message.text[:MAX_CONTENT],
        "components": _rows(message),
        "allowed_mentions": {"parse": []},
        "flags": SUPPRESS_EMBEDS,
    }


def _modal(modal: Modal) -> dict[str, Any]:
    return {
        "custom_id": _custom_id(modal.action, modal.delivery_id, None),
        "title": modal.title[:45],
        "components": [
            {
                "type": 18,  # Label
                "label": f.label[:45],
                "component": {
                    "type": 4,  # Text Input
                    "custom_id": f.id,
                    "style": 1,
                    "required": f.required,
                    "max_length": f.max_length,
                    **({"placeholder": f.placeholder[:100]} if f.placeholder else {}),
                },
            }
            for f in modal.fields
        ],
    }


def response_payload(reply: Reply) -> dict[str, Any]:
    if reply.kind == "ack":
        return {"type": 6}  # DEFERRED_UPDATE_MESSAGE — 아무것도 안 바꿈
    if reply.kind == "modal":
        assert reply.modal is not None
        return {"type": 9, "data": _modal(reply.modal)}
    assert reply.message is not None
    data = message_payload(reply.message)
    if reply.kind == "update":
        return {"type": 7, "data": data}
    return {"type": 4, "data": {**data, "flags": SUPPRESS_EMBEDS | EPHEMERAL}}


def is_ping(body: dict[str, Any]) -> bool:
    return body.get("type") == _PING


def _fields(components: list[dict[str, Any]]) -> dict[str, str]:
    """입력창 값 — Label(component) 또는 Action Row(components) 어느 모양이든."""
    out: dict[str, str] = {}
    for c in components:
        inner = [c["component"]] if "component" in c else c.get("components", [c])
        for item in inner:
            if "value" in item and "custom_id" in item:
                out[str(item["custom_id"])] = str(item["value"])
    return out


def parse_interaction(body: dict[str, Any]) -> Interaction | None:
    """버튼·선택·입력창만. 우리 것이 아니거나 모양이 다르면 None."""
    try:
        if body["type"] not in (_COMPONENT, _MODAL_SUBMIT):
            return None
        data = body["data"]
        parts = str(data["custom_id"]).split(":")
        if len(parts) not in (3, 4) or parts[0] != _PREFIX:
            return None
        user = body.get("user") or body["member"]["user"]
        return Interaction(
            id=str(body["id"]),
            external_user_id=str(user["id"]),
            action=parts[1],
            delivery_id=parts[2],
            index=int(parts[3]) if len(parts) == 4 else None,
            values=[str(v) for v in data.get("values", [])],
            fields=_fields(data.get("components", [])),
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
