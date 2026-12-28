"""메신저에 상관없는 메시지·상호작용 모양. 실제 모양은 infrastructure 가 만든다."""

from dataclasses import dataclass, field
from typing import Literal

ButtonStyle = Literal["primary", "secondary", "success", "danger"]


@dataclass(frozen=True)
class Button:
    label: str
    action: str = ""  # 비면 링크 버튼
    style: ButtonStyle = "secondary"
    index: int | None = None
    url: str | None = None


@dataclass(frozen=True)
class Select:
    action: str
    placeholder: str
    options: list[tuple[str, str]]  # (값, 보이는 글)


@dataclass(frozen=True)
class OutMessage:
    text: str
    buttons: list[Button] = field(default_factory=list)
    delivery_id: str = ""  # 버튼에 실리는 유일한 식별자
    select: Select | None = None


@dataclass(frozen=True)
class ModalField:
    id: str
    label: str
    required: bool
    max_length: int
    placeholder: str = ""


@dataclass(frozen=True)
class Modal:
    action: str
    delivery_id: str
    title: str
    fields: list[ModalField]


@dataclass(frozen=True)
class Interaction:
    """사용자가 버튼·선택·입력창을 쓴 것 하나."""

    id: str
    external_user_id: str
    action: str
    delivery_id: str
    index: int | None = None
    values: list[str] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Reply:
    """상호작용 응답. ack=아무것도 안 바꿈, update=그 메시지를 바꿈, private=본인에게만 새 글."""

    kind: Literal["ack", "update", "private", "modal"]
    message: OutMessage | None = None
    modal: Modal | None = None


@dataclass(frozen=True)
class Changed:
    """앱 화면이 다시 읽을 것 — 커밋한 뒤 보낸다."""

    date_keys: list[str] = field(default_factory=list)
    todo_ids: list[str] = field(default_factory=list)
    entry_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Outcome:
    reply: Reply
    changed: Changed | None = None
    # 원래 DM 메시지를 바꿀 때(본인에게만 보인 선택·확인에서 처리한 경우) — 응답 뒤 보낸다.
    edit_original: tuple[str, str, OutMessage] | None = None  # (channel, message_id, message)
    user_id: str = ""  # changed 를 알릴 사용자


@dataclass(frozen=True)
class Identity:
    external_user_id: str
    account_name: str
