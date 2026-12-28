from dataclasses import asdict
from datetime import date, datetime, timedelta

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.domain.exceptions.exceptions import ChatAccountAlreadyLinkedException
from app.chat.domain.models.chat import ChatConnection, ChatDelivery, ChatProvider
from app.chat.domain.repositories.repository import IChatRepository
from app.chat.infrastructure.persistence.models.chat_model import (
    ChatConnectionModel,
    ChatDeliveryModel,
    ChatReminderClaimModel,
)
from app.shared.infrastructure.database.errors import translate_unique_violations
from app.user.infrastructure.persistence.models.user_model import UserModel

_C = ChatConnectionModel
_D = ChatDeliveryModel


class ChatRepository(IChatRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _one(self, *where: object, for_update: bool = False) -> ChatConnection | None:
        # 조건부 UPDATE 를 직접 한 뒤에도 최신 값을 읽도록 populate_existing.
        stmt = select(_C).where(*where).execution_options(populate_existing=True)  # type: ignore[arg-type]
        if for_update:
            stmt = stmt.with_for_update()
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return _connection(model) if model else None

    async def find(
        self, user_id: str, provider: ChatProvider, for_update: bool = False
    ) -> ChatConnection | None:
        return await self._one(
            _C.user_id == user_id, _C.provider == provider, for_update=for_update
        )

    async def find_by_id(self, connection_id: str) -> ChatConnection | None:
        return await self._one(_C.id == connection_id)

    async def find_by_external(
        self, provider: ChatProvider, external_user_id: str
    ) -> ChatConnection | None:
        return await self._one(_C.provider == provider, _C.external_user_id == external_user_id)

    async def list_active(self, provider: ChatProvider) -> list[ChatConnection]:
        stmt = (
            select(_C)
            .join(UserModel, UserModel.id == _C.user_id)
            .where(
                _C.provider == provider,
                _C.status == "ok",
                or_(_C.schedule_enabled, _C.free_slot_enabled, _C.retro_enabled),
                UserModel.deleted_at.is_(None),
            )
        )
        return [_connection(m) for m in (await self._session.execute(stmt)).scalars()]

    async def save(self, connection: ChatConnection) -> ChatConnection:
        async with translate_unique_violations(
            {"uq_chat_connections_external": ChatAccountAlreadyLinkedException}
        ):
            merged = await self._session.merge(_C(**asdict(connection)))
            await self._session.flush()
        return _connection(merged)

    async def delete(self, user_id: str, provider: ChatProvider) -> None:
        # 배달·선점 기록은 FK cascade.
        await self._session.execute(
            delete(_C).where(_C.user_id == user_id, _C.provider == provider)
        )

    async def delete_all_for_user(self, user_id: str) -> None:
        await self._session.execute(delete(_C).where(_C.user_id == user_id))

    async def delete_deliveries(self, connection_id: str) -> None:
        await self._session.execute(delete(_D).where(_D.connection_id == connection_id))

    async def _update(self, *where: object, **values: object) -> bool:
        result = await self._session.execute(
            update(_C)
            .where(*where)  # type: ignore[arg-type]
            .values(**values)
            .returning(_C.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def set_status(self, connection_id: str, status: str) -> None:
        await self._update(_C.id == connection_id, status=status)

    async def set_dm_channel(self, connection_id: str, channel_id: str) -> None:
        await self._update(_C.id == connection_id, dm_channel_id=channel_id)

    async def mark_sent(self, connection_id: str, at: datetime) -> None:
        await self._update(_C.id == connection_id, last_sent_at=at)

    async def claim_retro(self, connection_id: str, day: date) -> bool:
        return await self._update(
            _C.id == connection_id,
            or_(_C.retro_sent_date.is_(None), _C.retro_sent_date < day),
            retro_sent_date=day,
        )

    async def claim_free_check(self, connection_id: str, gap_start: datetime) -> bool:
        return await self._update(
            _C.id == connection_id,
            or_(_C.free_checked_at.is_(None), _C.free_checked_at != gap_start),
            free_checked_at=gap_start,
        )

    async def claim_free_send(
        self, connection_id: str, day: date, now: datetime, per_day: int, spacing: timedelta
    ) -> bool:
        return await self._update(
            _C.id == connection_id,
            or_(_C.free_day.is_(None), _C.free_day != day, _C.free_count < per_day),
            or_(_C.free_sent_at.is_(None), _C.free_sent_at <= now - spacing),
            free_count=case((_C.free_day == day, _C.free_count + 1), else_=1),
            free_day=day,
            free_sent_at=now,
        )

    async def claim_reminder(self, connection_id: str, todo_key: str, start_at: datetime) -> bool:
        result = await self._session.execute(
            insert(ChatReminderClaimModel)
            .values(connection_id=connection_id, todo_key=todo_key, start_at=start_at)
            .on_conflict_do_nothing()
            .returning(ChatReminderClaimModel.todo_key)
        )
        return result.scalar_one_or_none() is not None

    async def add_delivery(self, delivery: ChatDelivery) -> None:
        self._session.add(_D(**asdict(delivery)))
        await self._session.flush()

    async def find_delivery(
        self, delivery_id: str, for_update: bool = False
    ) -> ChatDelivery | None:
        stmt = select(_D).where(_D.id == delivery_id).execution_options(populate_existing=True)
        if for_update:
            stmt = stmt.with_for_update()
        model = (await self._session.execute(stmt)).scalar_one_or_none()
        return _delivery(model) if model else None

    async def save_delivery(self, delivery: ChatDelivery) -> None:
        values = asdict(delivery)
        values.pop("id")
        await self._session.execute(
            update(_D)
            .where(_D.id == delivery.id)
            .values(**values)
            .execution_options(synchronize_session=False)
        )

    async def set_message_id(self, delivery_id: str, message_id: str, now: datetime) -> None:
        await self._session.execute(
            update(_D)
            .where(_D.id == delivery_id)
            .values(message_id=message_id, updated_at=now)
            .execution_options(synchronize_session=False)
        )

    async def open_pending(self, delivery_id: str) -> bool:
        result = await self._session.execute(
            update(_D)
            .where(_D.id == delivery_id, _D.state == "pending")
            .values(state="open", updated_at=func.now())
            .returning(_D.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def list_stale_pending(self, before: datetime) -> list[ChatDelivery]:
        stmt = select(_D).where(_D.state == "pending", _D.created_at < before)
        return [_delivery(m) for m in (await self._session.execute(stmt)).scalars()]

    async def purge(self, deliveries_before: datetime, claims_before: datetime) -> None:
        await self._session.execute(delete(_D).where(_D.created_at < deliveries_before))
        await self._session.execute(
            delete(ChatReminderClaimModel).where(ChatReminderClaimModel.start_at < claims_before)
        )


def _connection(m: ChatConnectionModel) -> ChatConnection:
    return ChatConnection(**{c.key: getattr(m, c.key) for c in _C.__table__.columns})


def _delivery(m: ChatDeliveryModel) -> ChatDelivery:
    return ChatDelivery(**{c.key: getattr(m, c.key) for c in _D.__table__.columns})
