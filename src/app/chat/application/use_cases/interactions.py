"""버튼·선택 메뉴·입력창 처리.

- 누른 Discord 사용자가 그 메시지를 받은 연결의 사용자여야 한다.
- 배달 행을 잠그고(`FOR UPDATE`) 처리한 interaction id 를 남겨, 두 번 누르거나 다시 와도 한 번만.
- 외부 호출은 없다(DB 와 Celery 예약뿐) — 3초 안에 바로 답한다.
- `changed` 는 호출자가 **커밋한 뒤** 앱에 알린다.
"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.chat.application import render
from app.chat.application.dtos.message import (
    Button,
    Changed,
    Interaction,
    Modal,
    ModalField,
    Outcome,
    OutMessage,
    Reply,
    Select,
)
from app.chat.application.ports import (
    ChatProposal,
    ChatTodoPort,
    MessengerPort,
    ProposalPort,
    SlotUnavailableError,
    SuggestionPort,
    Transaction,
)
from app.chat.application.use_cases.context import UserView, UserViews
from app.chat.domain.models.chat import ChatConnection, ChatDelivery
from app.chat.domain.repositories.repository import IChatRepository
from app.chat.domain.services.approval import one_click
from app.shared.domain.exceptions.base import BaseAppException

_TITLE_MAX = 200
_HANDLED_MAX = 50
_REASONS = {"AI_PROPOSAL_STALE": "stale", "JOURNAL_ENTRY_ALREADY_EXISTS": "exists"}
_ACTIONS = {
    "schedule": {"done", "undone"},
    "free_slot": {"slot", "other", "skip", "slotundo"},
    "retro": {"all", "pick", "sel", "confirm", "skip", "undo", "add", "addm", "undoadd"},
}


def _private(text: str, buttons: list[Button] | None = None, delivery_id: str = "") -> Outcome:
    return Outcome(Reply("private", OutMessage(text, buttons or [], delivery_id)))


def parse_day(raw: str, today: date) -> date | None:
    """빈 값·'내일' = 사용자 시간대의 내일."""
    value = raw.strip().casefold()
    if value in ("", "내일", "tomorrow"):
        return today + timedelta(days=1)
    if value in ("오늘", "today"):
        return today
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


class ChatInteractionUseCase:
    def __init__(
        self,
        repo: IChatRepository,
        todos: ChatTodoPort,
        suggestions: SuggestionPort,
        proposals: ProposalPort,
        messenger: MessengerPort,
        views: UserViews,
        tx: Transaction,
    ) -> None:
        self._repo = repo
        self._todos = todos
        self._suggestions = suggestions
        self._proposals = proposals
        self._messenger = messenger
        self._views = views
        self._tx = tx

    async def handle(self, interaction: Interaction, now: datetime | None = None) -> Outcome:
        now = now or datetime.now(UTC)
        delivery = await self._repo.find_delivery(interaction.delivery_id, for_update=True)
        connection = (
            await self._repo.find_by_id(delivery.connection_id) if delivery is not None else None
        )
        if delivery is None or connection is None:
            return _private(self._messenger.escape("만료된 메시지예요 / This message expired."))
        view = await self._views.of(delivery.user_id)
        if connection.external_user_id != interaction.external_user_id:
            return _private(view.t["not_yours"])
        if interaction.action not in _ACTIONS[delivery.kind]:
            return _private(view.t["expired"])
        if interaction.id in delivery.handled_interaction_ids:
            return Outcome(Reply("ack"))
        if delivery.state == "pending":
            return _private(view.t["expired"])
        if interaction.action == "add":  # 입력창 열기 — 아직 아무것도 바꾸지 않는다
            return self._modal(delivery, view)

        handler = getattr(self, f"_on_{interaction.action}")
        payload = dict(delivery.payload)
        try:
            async with self._tx.savepoint():
                outcome, state = await handler(
                    interaction, connection, delivery, payload, view, now
                )
        except SlotUnavailableError as e:
            return _private(view.t[e.reason])
        except BaseAppException as e:
            return _private(view.t["failed"].format(code=e.code))
        await self._repo.save_delivery(
            replace(
                delivery,
                payload=payload,
                state=state or delivery.state,
                handled_interaction_ids=[*delivery.handled_interaction_ids, interaction.id][
                    -_HANDLED_MAX:
                ],
                updated_at=now,
            )
        )
        done: Outcome = replace(outcome, user_id=delivery.user_id)
        return done

    # ── 1. 일정 알림 ──

    async def _on_done(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        return await self._toggle(interaction, delivery, payload, view, done=True)

    async def _on_undone(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        return await self._toggle(interaction, delivery, payload, view, done=False)

    async def _toggle(
        self,
        interaction: Interaction,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        done: bool,
    ) -> tuple[Outcome, str | None]:
        todos = [dict(t) for t in payload["todos"]]
        index = interaction.index
        if index is None or not 0 <= index < len(todos):
            return _private(view.t["expired"]), None
        item = todos[index]
        if bool(item.get("done")) == done:
            return _private(view.t["already"]), None
        current = await self._todos.get(delivery.user_id, item["id"])
        if current is None:  # 지운 일정(취소한 반복 회차 포함) — 고치면 되살아난다
            return _private(view.t["deleted"]), None
        # 그사이 앱에서 끝냈거나(끝냄) 다시 바꿨으면(되돌리기) 값은 두고 메시지만 맞춘다.
        changed = None
        if (current.status == "done") != done:
            status = "done" if done else item["status"]
            item["id"] = await self._todos.set_status(delivery.user_id, item["id"], status)
            changed = Changed([item["date_key"]], [item["id"]])
        item["done"] = done
        payload["todos"] = todos
        message = render.schedule_message(delivery.id, payload, view.t, self._messenger.escape)
        return Outcome(Reply("update", message), changed), None

    # ── 2. 빈 시간 추천 ──

    async def _on_slot(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "open":
            return _private(view.t["already"]), None
        applied = await self._suggestions.apply(
            delivery.user_id,
            payload["suggestion_id"],
            now,
            _shown_slot(payload),
            datetime.fromisoformat(payload["until_at"]),
        )
        title, _ = render.line(payload["title"], self._messenger.escape)
        if applied.slot:
            text = view.t["scheduled"].format(
                title=title, when=render.span(*applied.slot, view.tz)
            )
            # 방금 사용자가 정한 시각은 일정 알림을 또 보내지 않는다.
            todo = await self._todos.get(delivery.user_id, applied.todo_id)
            if todo is not None and todo.start is not None:
                await self._repo.claim_reminder(connection.id, todo.key, todo.start)
        else:
            text = view.t["moved_today"].format(title=title)
        message = OutMessage(text, [Button(view.t["undo"], "slotundo")], delivery.id)
        changed = Changed(applied.date_keys, [applied.todo_id])
        return Outcome(Reply("update", message), changed), "done"

    async def _on_other(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "open":
            return _private(view.t["already"]), None
        day = now.astimezone(view.tz).date()
        until = datetime.fromisoformat(payload["until_at"])
        picked = await self._suggestions.pick(
            delivery.user_id, day, now, until, set(payload["seen"])
        )
        if picked is None:
            return _private(view.t["no_other"]), None
        payload.update(
            suggestion_id=picked.id,
            seen=[*payload["seen"], picked.todo_id],
            title=picked.title,
            when=render.span(*picked.slot, view.tz) if picked.slot else "",
            slot=[x.isoformat() for x in picked.slot] if picked.slot else None,
            overdue=picked.kind == "overdue",
        )
        message = render.free_slot_message(delivery.id, payload, view.t, self._messenger.escape)
        return Outcome(Reply("update", message)), None

    async def _on_slotundo(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "done" or payload.get("undone"):
            return _private(view.t["already"]), None
        undone = await self._suggestions.undo(delivery.user_id, payload["suggestion_id"])
        payload["undone"] = True
        message = OutMessage(view.t["undone"])
        changed = Changed(undone.date_keys, [undone.todo_id])
        return Outcome(Reply("update", message), changed), None

    # ── 3. 회고 알림 + 공통 넘기기 ──

    async def _on_skip(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "open":
            return _private(view.t["already"]), None
        if delivery.kind == "free_slot":
            await self._suggestions.dismiss(delivery.user_id, payload["suggestion_id"])
        else:
            for proposal_id in dict.fromkeys(i["proposal_id"] for i in payload.get("items", [])):
                proposal = await self._proposals.get(delivery.user_id, proposal_id)
                if proposal is not None and proposal.status == "pending":
                    await self._proposals.dismiss(delivery.user_id, proposal_id)
        return Outcome(Reply("update", OutMessage(view.t["skipped"]))), "done"

    async def _on_all(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        indices = list(range(len(payload.get("items", []))))
        return await self._approve(connection, delivery, payload, view, indices, from_dm=True)

    async def _on_pick(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "open" or not payload.get("items"):
            return _private(view.t["already"]), None
        options = [
            (str(i), render.cut(item["label"].replace("\\", ""), 100)[0])
            for i, item in enumerate(payload["items"][:25])
        ]
        select = Select("sel", view.t["pick_prompt"], options)
        message = OutMessage(view.t["pick_prompt"], [], delivery.id, select)
        return Outcome(Reply("private", message)), None

    async def _on_sel(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        total = len(payload.get("items", []))
        indices = sorted({int(v) for v in interaction.values if v.isdigit() and int(v) < total})
        if not indices:
            return _private(view.t["expired"]), None
        return await self._approve(connection, delivery, payload, view, indices, from_dm=False)

    async def _on_confirm(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "open":
            return _private(view.t["already"]), None
        # 확인창마다 번호가 다르다 — 지난 확인창으로는 나중에 고른 항목이 적용되지 않는다.
        pending = payload.get("pending_selection")
        if not pending or interaction.index != pending["n"]:
            return _private(view.t["expired"]), None
        return await self._approve(
            connection, delivery, payload, view, pending["indices"], from_dm=False, confirmed=True
        )

    async def _approve(
        self,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        indices: list[int],
        from_dm: bool,
        confirmed: bool = False,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "open" or not payload.get("items"):
            return _private(view.t["already"]), None
        items = [payload["items"][i] for i in indices]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            grouped.setdefault(item["proposal_id"], []).append(item)
        proposals: dict[str, ChatProposal | None] = {
            pid: await self._proposals.get(delivery.user_id, pid) for pid in grouped
        }

        needs_confirm = any(i["truncated"] for i in items) or any(
            p is not None and not one_click(p.provenance) for p in proposals.values()
        )
        if needs_confirm and not confirmed:
            n = payload.get("confirm_seq", 0) + 1
            payload["confirm_seq"] = n
            payload["pending_selection"] = {"n": n, "indices": indices}
            lines = [view.t["confirm_prompt"], *(f"• {i['label']}" for i in items)]
            if any(i["truncated"] for i in items):
                lines.append(view.t["truncated"])
            text = render.cut("\n".join(lines), render.MAX_TEXT)[0]
            button = Button(view.t["confirm"], "confirm", "danger", index=n)
            return _private(text, [button], delivery.id), None

        applied_ids: list[str] = []
        failures: list[str] = []
        changes: list[Changed] = []
        for proposal_id, group in grouped.items():
            try:
                # 제안마다 따로 — 하나가 실패해도 나머지는 적용한다.
                async with self._tx.savepoint():
                    result = await self._proposals.apply(
                        delivery.user_id,
                        proposal_id,
                        [i["key"] for i in group],
                        # 확인 없이 한 번에 승인한 것만 '커밋을 읽고 만든 것' 으로 남는다.
                        commit_origin=not needs_confirm,
                    )
            except BaseAppException as e:
                reason = view.t[_REASONS[e.code]] if e.code in _REASONS else e.code
                failures.extend(
                    view.t["apply_failed"].format(title=i["label"], reason=reason) for i in group
                )
                continue
            applied_ids.append(proposal_id)
            changes.append(_changes(result))

        payload.pop("pending_selection", None)
        payload["applied"] = applied_ids
        done = [i["label"] for i in items if i["proposal_id"] in applied_ids]
        lines = [view.t["applied"], *(f"• {x}" for x in done)] if done else []
        message = OutMessage(
            render.cut("\n".join([*lines, *failures]), render.MAX_TEXT)[0],
            [Button(view.t["undo"], "undo")] if applied_ids else [],
            delivery.id,
        )
        changed = _merge(changes) if changes else None
        if from_dm:
            return Outcome(Reply("update", message), changed), "done"
        edit = (
            (connection.dm_channel_id, delivery.message_id, message)
            if connection.dm_channel_id and delivery.message_id
            else None
        )
        # 본인에게만 보이는 선택·확인 메시지는 결과 한 줄로 닫고, 원래 메시지를 결과로 바꾼다.
        ack = OutMessage(view.t["applied"] if applied_ids else "\n".join(failures))
        return Outcome(Reply("update", ack), changed, edit), "done"

    async def _on_undo(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        if delivery.state != "done" or not payload.get("applied"):
            return _private(view.t["already"]), None
        changes: list[Changed] = []
        skipped = False
        for proposal_id in reversed(payload["applied"]):
            proposal = await self._proposals.get(delivery.user_id, proposal_id)
            if proposal is None or proposal.status != "applied" or not proposal.undoable:
                skipped = True
                continue
            skipped = bool(await self._proposals.undo(delivery.user_id, proposal_id)) or skipped
            changes.append(_changes(proposal))
        payload["applied"] = []
        text = view.t["undone"] + (f"\n{view.t['undo_skipped']}" if skipped else "")
        changed = _merge(changes) if changes else None
        return Outcome(Reply("update", OutMessage(text)), changed), None

    # ── 직접 추가 ──

    def _modal(self, delivery: ChatDelivery, view: UserView) -> Outcome:
        fields = [
            ModalField("title", view.t["modal_name"], True, _TITLE_MAX),
            ModalField("date", view.t["modal_date"], False, 10, view.t["modal_date_hint"]),
        ]
        modal = Modal("addm", delivery.id, view.t["modal_title"], fields)
        return Outcome(Reply("modal", modal=modal))

    async def _on_addm(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        title = " ".join(interaction.fields.get("title", "").split())[:_TITLE_MAX]
        if not title:
            return _private(view.t["bad_title"]), None
        # 빈 날짜는 **누른 때**의 내일(사용자 시간대).
        day = parse_day(interaction.fields.get("date", ""), now.astimezone(view.tz).date())
        if day is None:
            return _private(view.t["bad_date"]), None
        todo_id = await self._todos.create(delivery.user_id, title, day.isoformat())
        added = [*payload.get("added", []), {"todo_id": todo_id, "date_key": day.isoformat()}]
        payload["added"] = added
        shown, _ = render.line(title, self._messenger.escape)
        text = view.t["added"].format(title=shown, date=day.isoformat())
        button = Button(view.t["undo"], "undoadd", index=len(added) - 1)
        outcome = _private(text, [button], delivery.id)
        return replace(outcome, changed=Changed([day.isoformat()], [todo_id])), None

    async def _on_undoadd(
        self,
        interaction: Interaction,
        connection: ChatConnection,
        delivery: ChatDelivery,
        payload: dict[str, Any],
        view: UserView,
        now: datetime,
    ) -> tuple[Outcome, str | None]:
        added = [dict(a) for a in payload.get("added", [])]
        index = interaction.index
        if index is None or not 0 <= index < len(added) or added[index].get("undone"):
            return _private(view.t["already"]), None
        item = added[index]
        if await self._todos.get(delivery.user_id, item["todo_id"]) is not None:
            await self._todos.delete(delivery.user_id, item["todo_id"])
        item["undone"] = True
        payload["added"] = added
        changed = Changed([item["date_key"]], [item["todo_id"]])
        return Outcome(Reply("update", OutMessage(view.t["add_undone"])), changed), None


def _shown_slot(payload: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """메시지에 보인 시각 — 그사이 앱이 추천을 다시 계산했어도 이 시각을 적용한다."""
    slot = payload.get("slot")
    return (datetime.fromisoformat(slot[0]), datetime.fromisoformat(slot[1])) if slot else None


def _changes(proposal: ChatProposal) -> Changed:
    dates: list[str] = []
    todo_ids: list[str] = []
    entry_ids: list[str] = []
    applied = proposal.applied or {}
    for item in proposal.items:
        record = applied.get(item["key"])
        if record is None:
            continue
        for side in (item.get("before"), item.get("after")):
            if side and side.get("date_key"):
                dates.append(side["date_key"])
        if record.get("todo_id"):
            todo_ids.append(record["todo_id"])
        if record.get("entry_id"):
            entry_ids.append(record["entry_id"])
    return Changed(dates, todo_ids, entry_ids)


def _merge(changes: list[Changed]) -> Changed:
    return Changed(
        sorted({d for c in changes for d in c.date_keys}),
        list(dict.fromkeys(i for c in changes for i in c.todo_ids)),
        list(dict.fromkeys(i for c in changes for i in c.entry_ids)),
    )
