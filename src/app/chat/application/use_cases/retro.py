"""회고 알림 메시지 — AI 차례가 만든 제안을 골라 담거나, 못 만들었으면 짧게 알린다."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.chat.application import render
from app.chat.application.ports import (
    ChatProposal,
    ChatRetroPort,
    ChatTodoPort,
    MessengerPort,
    ProposalPort,
    Transaction,
)
from app.chat.application.use_cases.context import UserView, UserViews
from app.chat.application.use_cases.sender import ChatSender
from app.chat.domain.models.chat import ChatDelivery
from app.chat.domain.repositories.repository import IChatRepository
from app.chat.domain.services.approval import one_click

# 이보다 오래 pending 이면 작업이 죽었거나 밀린 것 — 짧은 메시지를 대신 보낸다.
STALE_AFTER = timedelta(minutes=10)

# 고정 프롬프트 차례에 모델에게 넘기는 도구. 제안은 add·move·retro_draft 뿐이다.
RETRO_TOOLS = frozenset(
    {
        "list_todos",
        "search_todos",
        "list_events",
        "list_commits",
        "list_retros",
        "read_retro",
        "get_retro_template",
        "propose_todos",
        "propose_moves",
        "propose_retro_draft",
    }
)
_KINDS = ("retro_draft", "add", "move")


def prompt(day: date) -> str:
    tomorrow = day + timedelta(days=1)
    return (
        f"Evening wrap-up for {day.isoformat()}. 1) Read that day's todos and commits and the "
        f"daily retrospective template, then call propose_retro_draft for {day.isoformat()} "
        "(skip this if it already has one). Write only what the records show. 2) Propose up to "
        f"4 todos for {tomorrow.isoformat()} with propose_todos (or propose_moves for "
        "unfinished ones). Never propose a todo that already exists. Propose nothing else."
    )


def _norm(title: str) -> str:
    return " ".join(title.split()).casefold()


class RetroMessageUseCase:
    def __init__(
        self,
        repo: IChatRepository,
        proposals: ProposalPort,
        todos: ChatTodoPort,
        retros: ChatRetroPort,
        messenger: MessengerPort,
        sender: ChatSender,
        views: UserViews,
        tx: Transaction,
        app_url: str,
    ) -> None:
        self._repo = repo
        self._proposals = proposals
        self._todos = todos
        self._retros = retros
        self._messenger = messenger
        self._sender = sender
        self._views = views
        self._tx = tx
        self._app_url = app_url

    async def deliver(
        self, delivery_id: str, conversation_id: str | None, now: datetime | None = None
    ) -> bool:
        """pending 배달을 보낸다. conversation_id 가 없으면 짧은 메시지."""
        if not await self._repo.open_pending(delivery_id):
            return False  # 다른 쪽이 이미 보냈거나 연결이 지워졌다
        delivery = await self._repo.find_delivery(delivery_id)
        assert delivery is not None
        connection = await self._repo.find_by_id(delivery.connection_id)
        if connection is None:
            await self._tx.commit()
            return False
        if not delivery.payload.get("forced") and await self._retros.exists(
            delivery.user_id, delivery.payload["date"]
        ):
            # AI 차례를 기다리는 사이 회고를 썼다 — '아직 안 썼어요' 를 보내지 않는다.
            await self._tx.commit()
            return False
        view = await self._views.of(delivery.user_id)
        proposals = (
            await self._proposals.list_for_conversation(conversation_id) if conversation_id else []
        )
        today = (now or datetime.now(UTC)).astimezone(view.tz).date()
        payload = await self._compose(delivery, view, proposals, today)
        delivery = replace(delivery, state="open", payload=payload, updated_at=datetime.now(UTC))
        await self._repo.save_delivery(delivery)
        await self._tx.commit()
        message = render.retro_message(delivery.id, payload, view.t, self._app_url)
        return await self._sender.send(connection, delivery, message) == "sent"

    async def _compose(
        self, delivery: ChatDelivery, view: UserView, proposals: list[ChatProposal], today: date
    ) -> dict[str, Any]:
        t, escape = view.t, self._messenger.escape
        day = date.fromisoformat(delivery.payload["date"])
        exists = await self._retros.exists(delivery.user_id, day.isoformat())
        forced = bool(delivery.payload.get("forced"))
        ordered = sorted(
            (p for p in proposals if p.status == "pending" and p.kind in _KINDS),
            key=lambda p: _KINDS.index(p.kind),
        )
        have = {
            (todo.date_key, _norm(todo.title))
            for todo in await self._todos.list_between(
                delivery.user_id, day, day + timedelta(days=31)
            )
        }
        items: list[dict[str, Any]] = []
        draft = ""
        todo_lines: list[str] = []
        warn = cut_off = False
        for p in ordered:
            for item in p.items:
                if len(items) >= render.MAX_ITEMS:
                    cut_off = True
                    break
                if p.kind == "retro_draft":
                    after = item["after"]
                    if (
                        exists
                        or draft
                        or after["date_key"] != day.isoformat()
                        or after.get("retro_type", "daily") != "daily"
                    ):
                        continue
                    draft, truncated = render.quote(after["content"], escape)
                    label = t["retro_item"]
                else:
                    after = item["after"]
                    if p.kind == "add":
                        key = (after["date_key"], _norm(item["title"]))
                        if key in have:
                            continue  # 이미 있는 할 일은 다시 제안하지 않는다
                        have.add(key)
                    text, truncated = render.proposal_line(
                        p.kind, item, day, view.tz, t, escape, today
                    )
                    label = text
                    todo_lines.append(f"{len(todo_lines) + 1}. {text}")
                warn = warn or not one_click(p.provenance)
                cut_off = cut_off or truncated
                items.append(
                    {
                        "proposal_id": p.id,
                        "key": item["key"],
                        "kind": p.kind,
                        "label": label,
                        "truncated": truncated,
                    }
                )

        # 자정을 넘겨 보내면 '오늘/내일' 대신 날짜를 쓴다.
        late = "_on" if today > day else ""
        kind = "retro_forced" if forced else "retro_draft" if draft else "retro_missing"
        head = t[kind + late].format(date=render.short_date(day))
        parts = [head]
        if draft:
            parts.append(draft)
        if todo_lines:
            ask = t["ask_todos" + late].format(date=render.short_date(day + timedelta(days=1)))
            parts.append(ask + "\n" + "\n".join(todo_lines))
        foot: list[str] = []
        if warn:
            foot.append(t["warning"])
        body = "\n".join(parts)
        room = render.MAX_TEXT - sum(len(x) + 1 for x in (*foot, t["truncated"], self._app_url))
        body, over = render.cut(body, room)
        if over:
            # 잘려서 안 보이는 항목이 있다 — 모두 한 번 더 확인받는다.
            cut_off = True
            for item in items:
                item["truncated"] = True
        if cut_off:
            foot += [t["truncated"], self._app_url]
        return {
            **delivery.payload,
            "items": items,
            "body": "\n".join([body, *foot]),
            "cut": cut_off,
        }
