"""메신저 연동 흐름 — 실제 DB 와 실제 Dishka 컨테이너, 바깥(Discord·Redis·Celery·모델)만 가짜.

시각은 2027-03-01(월) Asia/Seoul 기준으로 직접 넘긴다. 기본 일하는 시간은 09:00–18:00.
"""

import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from _testdb import require_test_db_url
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from dishka import Provider, Scope, make_async_container, provide
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.application.ports import ChatModelPort, CommitPort
from app.ai.application.use_cases.proposals import ProposalsUseCase
from app.ai.application.use_cases.suggestions import (
    ApplySuggestionUseCase,
    GetSuggestionsUseCase,
)
from app.ai.application.use_cases.usage import AiUsageService
from app.ai.domain.exceptions.exceptions import (
    AiProposalConfirmRequiredException,
    AiUsageLimitExceededException,
)
from app.ai.domain.models.agent import ModelTurn, ToolCall
from app.ai.infrastructure.container.providers import AiProvider
from app.auth.application.use_cases.delete_account import DeleteAccountUseCase
from app.auth.infrastructure.container.providers import AuthProvider
from app.calendars.infrastructure.container.providers import CalendarsProvider
from app.chat.application.dtos.message import Changed, Identity, Interaction, OutMessage
from app.chat.application.ports import (
    ChangePublisher,
    MessengerPort,
    MessengerSendError,
    OAuthStateStore,
    RetroJobQueue,
    SendNowLimiter,
)
from app.chat.application.use_cases.connections import ChatConnectionsUseCase
from app.chat.application.use_cases.interactions import ChatInteractionUseCase
from app.chat.domain.exceptions.exceptions import (
    ChatAccountAlreadyLinkedException,
    ChatDeliveryBlockedException,
    ChatOAuthFailedException,
    ChatProviderUnavailableException,
    ChatSendRateLimitedException,
)
from app.chat.domain.repositories.repository import IChatRepository
from app.chat.infrastructure.adapters.platform import RedisOAuthStateStore, RedisSendNowLimiter
from app.chat.infrastructure.container.providers import ChatProvider
from app.chat.infrastructure.discord.render import escape
from app.chat.presentation.router import router as chat_router
from app.data.infrastructure.container.providers import DataProvider
from app.settings.domain.models.preferences import QuietHours
from app.settings.domain.models.user_settings import UserSettings
from app.settings.domain.repositories.repository import IUserSettingsRepository
from app.shared.domain.context.user_context import UserContext
from app.shared.infrastructure.config.settings import get_settings
from app.shared.infrastructure.container.providers import (
    AppProvider,
    HttpSessionProvider,
    RequestProvider,
)
from app.todo.application.use_cases.delete_todo import DeleteTodoUseCase
from app.todo.domain.repositories.repository import ITodoRepository
from app.todo.infrastructure.container.providers import TodoProvider
from app.worker.tasks import chat as chat_tasks
from app.worker.tasks import run_ai_turn

_TZ = ZoneInfo("Asia/Seoul")
_USER = "usr_chat_flow"
_OTHER = "usr_chat_other"
_DISCORD = "900001"
_DAY = date(2027, 3, 1)


def at(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2027, 3, day, hour, minute, tzinfo=_TZ).astimezone(UTC)


# ── 가짜 바깥 ────────────────────────────────────────────────────────────


class FakeMessenger:
    provider = "discord"

    def __init__(self) -> None:
        self.available = True
        self.sent: list[OutMessage] = []
        self.blocked = False
        self.failing = False
        self.fail_next = 0
        self.failing_channels: set[str] = set()
        self.during_send = None  # 보내는 도중에 할 일(메시지를 받자마자 누른 버튼)
        self.account = _DISCORD

    def escape(self, value: str) -> str:
        return escape(value)

    def authorize_url(self, state: str) -> str:
        return f"https://discord.test/authorize?state={state}"

    async def identify(self, code: str) -> Identity:
        return Identity(self.account, "민수")

    async def open_dm(self, external_user_id: str) -> str:
        return f"dm-{external_user_id}"

    async def send(self, channel_id: str, message: OutMessage) -> str:
        if self.blocked:
            raise ChatDeliveryBlockedException("50007")
        if self.failing or channel_id in self.failing_channels:
            raise MessengerSendError("429")
        if self.fail_next:
            self.fail_next -= 1
            raise MessengerSendError("429")
        self.sent.append(message)
        if self.during_send is not None:
            hook, self.during_send = self.during_send, None
            await hook(message)
        return f"msg-{len(self.sent)}"

    async def edit(self, channel_id: str, message_id: str, message: OutMessage) -> None:
        self.sent.append(message)


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def setex(self, key, ttl, value):
        self.data[key] = value

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    async def expire(self, key, ttl):
        pass

    async def publish(self, channel, message):
        pass


class Jobs:
    def __init__(self) -> None:
        self.ids: list[str] = []

    def enqueue(self, delivery_id: str) -> None:
        self.ids.append(delivery_id)


class Publisher:
    """발행 시점에 **다른 연결**로 DB 를 읽어 둔다 — 커밋 뒤에 보냈는지 확인."""

    def __init__(self) -> None:
        self.events: list[tuple[str, Changed, list[str]]] = []

    async def changed(self, user_id: str, change: Changed) -> None:
        engine = create_async_engine(require_test_db_url())
        async with engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT status FROM todos WHERE user_id = :u ORDER BY id"), {"u": user_id}
            )
            self.events.append((user_id, change, [r[0] for r in rows]))
        await engine.dispose()


class Model:
    def __init__(self) -> None:
        self.turns: list[ModelTurn] = []
        self.tools: list[list[str]] = []
        self.histories: list[str] = []

    async def generate(self, system, history, tools):
        self.tools.append([t.name for t in tools])
        self.histories.append(repr(history))
        return self.turns.pop(0)


class Commits:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def messages_on(self, user_id, day):
        return []

    async def list_range(self, user_id, start, end):
        return self.rows


class Fakes(Provider):
    scope = Scope.APP

    def __init__(self) -> None:
        super().__init__()
        self.messenger_ = FakeMessenger()
        self.jobs = Jobs()
        self.publisher_ = Publisher()
        self.redis = FakeRedis()
        self.model = Model()
        self.commits = Commits()

    @provide
    def messenger(self) -> MessengerPort:
        return self.messenger_

    @provide
    def retro_jobs(self) -> RetroJobQueue:
        return self.jobs

    @provide
    def publisher(self) -> ChangePublisher:
        return self.publisher_

    @provide
    def state_store(self) -> OAuthStateStore:
        return RedisOAuthStateStore(self.redis)

    @provide
    def limiter(self) -> SendNowLimiter:
        return RedisSendNowLimiter(self.redis)

    @provide
    def chat_model(self) -> ChatModelPort:
        return self.model

    @provide(scope=Scope.REQUEST)
    def commit_port(self) -> CommitPort:
        return self.commits


class World:
    def __init__(self, container, fakes: Fakes) -> None:
        self.container = container
        self.fakes = fakes
        self._ids = 0

    @property
    def sent(self) -> list[OutMessage]:
        return self.fakes.messenger_.sent

    async def sql(self, query: str, **params):
        async with self.container() as request:
            result = await (await request.get(AsyncSession)).execute(text(query), params)
            return result.all() if result.returns_rows else []

    async def get(self, dependency, call):
        async with self.container() as request:
            return await call(await request.get(dependency))

    async def todo(
        self, todo_id: str, title: str, start: datetime | None = None, minutes: int = 60,
        day: date = _DAY, status: str = "not-start", user: str = _USER,
    ) -> None:  # fmt: skip
        await self.sql(
            "INSERT INTO todos (id, user_id, title, status, date_key, created_at, tags,"
            " start_time, end_time, timezone) VALUES (:id, :u, :t, :s, :d, now(), '{}',"
            " :a, :b, :tz)",
            id=todo_id, u=user, t=title, s=status, d=day.isoformat(), a=start,
            b=start + timedelta(minutes=minutes) if start else None,
            tz="Asia/Seoul" if start else None,
        )  # fmt: skip

    async def connect(self, **changes) -> str:
        async with self.container() as request:
            uc = await request.get(ChatConnectionsUseCase)
            url = await uc.connect_init(_USER, "discord")
            await uc.handle_callback("discord", "code", url.split("state=")[1])
        self.sent.clear()
        async with self.container() as request:
            repo = await request.get(IChatRepository)
            connection = await repo.find(_USER, "discord")
            if changes:
                connection = await repo.save(replace(connection, **changes))
        return connection.id

    async def only(self, **kind_flags) -> str:
        """지정한 종류만 켠 연결."""
        flags = {"schedule_enabled": False, "free_slot_enabled": False, "retro_enabled": False}
        return await self.connect(**{**flags, **kind_flags})

    async def settings(self, **changes) -> None:
        async def save(repo):
            await repo.save(replace(UserSettings.default(_USER), **changes))

        await self.get(IUserSettingsRepository, save)

    async def tick(self, now: datetime) -> None:
        await chat_tasks.run_ticks(self.container, now)

    async def click(
        self, message: OutMessage, action: str, now: datetime, *, index: int | None = None,
        user: str = _DISCORD, values: list[str] | None = None,
        fields: dict[str, str] | None = None, interaction_id: str | None = None,
    ):  # fmt: skip
        self._ids += 1
        interaction = Interaction(
            id=interaction_id or f"int-{self._ids}",
            external_user_id=user,
            action=action,
            delivery_id=message.delivery_id,
            index=index,
            values=values or [],
            fields=fields or {},
        )
        return await self.get(ChatInteractionUseCase, lambda uc: uc.handle(interaction, now))


@pytest.fixture
async def world(monkeypatch):
    engine = create_async_engine(require_test_db_url())
    try:
        async with engine.begin() as s:
            if await s.scalar(text("SELECT to_regclass('public.chat_connections')")) is None:
                pytest.skip("TEST_DATABASE_URL 의 DB 가 최신 마이그레이션이 아니다")
    except OSError:
        pytest.skip("test DB unavailable")

    async def cleanup() -> None:
        async with engine.begin() as s:
            await s.execute(
                text("DELETE FROM users WHERE id IN (:a, :b)"), {"a": _USER, "b": _OTHER}
            )

    await cleanup()
    async with engine.begin() as s:
        for user in (_USER, _OTHER):
            await s.execute(
                text(
                    "INSERT INTO users (id, email, created_at, country, timezone)"
                    " VALUES (:id, :e, now(), 'KR', 'Asia/Seoul')"
                ),
                {"id": user, "e": f"{user}@example.invalid"},
            )
    fakes = Fakes()
    container = make_async_container(
        AppProvider(), RequestProvider(), CalendarsProvider(), AiProvider(), DataProvider(),
        ChatProvider(),
        TodoProvider(),
        AuthProvider(), fakes,
    )  # fmt: skip
    monkeypatch.setattr(run_ai_turn, "_container", container)
    yield World(container, fakes)
    await container.close()
    await cleanup()
    await engine.dispose()


# ── 연결 ────────────────────────────────────────────────────────────────


async def test_state_is_single_use_and_account_links_once(world):
    async with world.container() as request:
        uc = await request.get(ChatConnectionsUseCase)
        state = (await uc.connect_init(_USER, "discord")).split("state=")[1]
        await uc.handle_callback("discord", "code", state)
        with pytest.raises(ChatOAuthFailedException):
            await uc.handle_callback("discord", "code", state)  # 재사용
        with pytest.raises(ChatOAuthFailedException):
            await uc.handle_callback("discord", "code", "never-issued")
    async with world.container() as request:
        uc = await request.get(ChatConnectionsUseCase)
        state = (await uc.connect_init(_OTHER, "discord")).split("state=")[1]
        with pytest.raises(ChatAccountAlreadyLinkedException):
            await uc.handle_callback("discord", "code", state)
    assert "연결" in world.sent[0].text


async def test_unconfigured_and_slack_are_unavailable(world):
    async with world.container() as request:
        uc = await request.get(ChatConnectionsUseCase)
        listed = await uc.list_all(_USER)
        assert [(p, a) for p, _, a in listed] == [("discord", True), ("slack", False)]
        with pytest.raises(ChatProviderUnavailableException):
            await uc.connect_init(_USER, "slack")
        world.fakes.messenger_.available = False
        assert [a for _, _, a in await uc.list_all(_USER)] == [False, False]
        with pytest.raises(ChatProviderUnavailableException):
            await uc.connect_init(_USER, "discord")


async def test_blocked_dm_marks_the_connection_and_stops_sending(world):
    world.fakes.messenger_.blocked = True
    await world.connect()
    [(status,)] = await world.sql(
        "SELECT status FROM chat_connections WHERE user_id = :u", u=_USER
    )
    assert status == "blocked"
    with pytest.raises(ChatDeliveryBlockedException):
        await world.get(ChatConnectionsUseCase, lambda uc: uc.send_now(_USER, "discord"))
    world.fakes.messenger_.blocked = False
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    assert world.sent == []  # blocked 연결에는 보내지 않는다


async def test_send_now_is_rate_limited_and_leaves_the_daily_one(world):
    await world.only(retro_enabled=True)
    await world.get(ChatConnectionsUseCase, lambda uc: uc.send_now(_USER, "discord"))
    assert len(world.fakes.jobs.ids) == 1
    with pytest.raises(ChatSendRateLimitedException):
        await world.get(ChatConnectionsUseCase, lambda uc: uc.send_now(_USER, "discord"))
    [(sent_date,)] = await world.sql(
        "SELECT retro_sent_date FROM chat_connections WHERE user_id = :u", u=_USER
    )
    assert sent_date is None


# ── 1. 일정 알림 ─────────────────────────────────────────────────────────


async def test_reminder_once_per_todo_and_again_when_moved(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "팀 회의", at(14))
    await world.todo("todo_c2", "디자인 리뷰", at(14))
    await world.todo("todo_c3", "끝낸 일", at(14), status="done")
    await world.todo("todo_c4", "시각 없음")
    await world.tick(at(13, 49))
    assert world.sent == []
    await world.tick(at(13, 50))
    await world.tick(at(13, 51))
    [message] = world.sent  # 같은 시각은 한 통, 한 번만
    assert "10분 뒤" in message.text and "14:00–15:00" in message.text
    assert "팀 회의" in message.text and "디자인 리뷰" in message.text
    assert "끝낸 일" not in message.text and len(message.buttons) == 2

    await world.sql(
        "UPDATE todos SET start_time = :a, end_time = :b WHERE id = 'todo_c1'",
        a=at(16), b=at(17),
    )  # fmt: skip
    await world.tick(at(15, 55))  # 새 시각에 한 번 더, 남은 시간은 실제 값
    assert len(world.sent) == 2 and "5분 뒤" in world.sent[1].text
    await world.tick(at(16, 1))
    assert len(world.sent) == 2


async def test_lead_zero_sends_the_just_started_one_only(world):
    await world.only(schedule_enabled=True, lead_minutes=0)
    await world.todo("todo_c1", "지금", at(14))
    await world.todo("todo_c2", "한참 전", at(13, 30))
    await world.tick(at(13, 59))
    assert world.sent == []
    await world.tick(at(14) + timedelta(seconds=20))
    [message] = world.sent
    assert "지금 시작" in message.text and "한참 전" not in message.text


async def test_quiet_hours_drop_the_reminder(world):
    await world.settings(quiet_hours=QuietHours(enabled=True, start="13:00", end="15:00"))
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    await world.settings()
    await world.tick(at(13, 55))
    assert world.sent == []


async def test_repeating_virtual_and_past_midnight_todos(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c_series", "아침 운동", at(7, day=1))
    await world.sql(
        "UPDATE todos SET recurrence_rule = CAST(:r AS jsonb) WHERE id = 'todo_c_series'",
        r=json.dumps({"unit": "day", "interval": 1}),
    )
    await world.todo("todo_c_night", "심야 배포", at(0, 5, day=3), day=date(2027, 3, 3))
    await world.tick(at(6, 50, day=2))  # 가상 회차
    assert "아침 운동" in world.sent[-1].text
    await world.tick(at(23, 56, day=2))  # 자정 너머
    assert "심야 배포" in world.sent[-1].text and len(world.sent) == 2

    # 가상 회차의 [끝냄] → 예외 row 가 생겨도 같은 회차를 또 알리지 않는다.
    outcome = await world.click(world.sent[0], "done", at(6, 51, day=2), index=0)
    assert outcome.changed.date_keys == ["2027-03-02"]
    await world.tick(at(6, 55, day=2))
    assert len(world.sent) == 2


async def test_one_failing_send_does_not_block_another_user(world):
    await world.only(schedule_enabled=True)
    await _connect_other(world)
    await world.todo("todo_c1", "회의", at(14))
    await world.todo("todo_o1", "점심 약속", at(14), user=_OTHER)
    world.fakes.messenger_.failing_channels = {f"dm-{_DISCORD}"}
    await world.tick(at(13, 50))  # 예외가 작업 밖으로 나오지 않는다
    assert [("점심 약속" in m.text) for m in world.sent] == [True]
    world.fakes.messenger_.failing_channels = set()
    await world.tick(at(13, 51))
    assert len(world.sent) == 1  # 선점 뒤 실패는 다시 보내지 않는다


async def _connect_other(world: World) -> None:
    world.fakes.messenger_.account = "900002"
    async with world.container() as request:
        uc = await request.get(ChatConnectionsUseCase)
        url = await uc.connect_init(_OTHER, "discord")
        await uc.handle_callback("discord", "code", url.split("state=")[1])
    world.fakes.messenger_.account = _DISCORD
    await world.sql(
        "UPDATE chat_connections SET free_slot_enabled = false, retro_enabled = false"
        " WHERE user_id = :u",
        u=_OTHER,
    )
    world.sent.clear()


async def test_done_button_checks_the_user_and_applies_once(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    [message] = world.sent

    outcome = await world.click(message, "done", at(13, 52), index=0, user="555")
    assert outcome.reply.kind == "private"
    [(status,)] = await world.sql("SELECT status FROM todos WHERE id = 'todo_c1'")
    assert status == "not-start"

    first = await world.click(message, "done", at(13, 53), index=0, interaction_id="same")
    again = await world.click(message, "done", at(13, 53), index=0, interaction_id="same")
    second = await world.click(message, "done", at(13, 54), index=0)
    assert first.reply.kind == "update" and first.changed.todo_ids == ["todo_c1"]
    assert again.reply.kind == "ack" and again.changed is None
    assert second.reply.kind == "private" and second.changed is None

    undone = await world.click(message, "undone", at(13, 55), index=0)
    assert undone.reply.kind == "update"
    [(status,)] = await world.sql("SELECT status FROM todos WHERE id = 'todo_c1'")
    assert status == "not-start"


# ── 2. 빈 시간 추천 ──────────────────────────────────────────────────────


async def test_free_slot_is_silent_without_a_suggestion(world):
    await world.only(free_slot_enabled=True)
    await world.tick(at(9, 1))
    assert world.sent == []


async def test_free_slot_twice_a_day_two_hours_apart(world):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.todo("todo_block1", "회의", at(10, 30), minutes=30)
    await world.todo("todo_block2", "점심", at(12, 30), minutes=30)
    await world.todo("todo_block3", "면담", at(14, 30), minutes=30)
    await world.tick(at(9, 1))  # 빈 구간 09:00–10:30
    await world.tick(at(9, 2))
    assert len(world.sent) == 1 and "문서 정리" in world.sent[0].text
    assert "10:30까지" in world.sent[0].text
    await world.tick(at(11))  # 2시간이 안 지남
    assert len(world.sent) == 1
    await world.tick(at(13, 1))
    assert len(world.sent) == 2
    await world.tick(at(15, 1))  # 하루 두 번까지
    assert len(world.sent) == 2
    assert [b.action for b in world.sent[0].buttons] == ["slot", "other", "skip"]


async def test_free_slot_never_suggests_a_time_outside_the_gap(world):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")  # 기본 길이 60분
    await world.todo("todo_block1", "회의", at(9, 30), minutes=30)
    await world.tick(at(9, 1))  # 30분 구간 — 남은 시간에 맞춰 줄인다
    [message] = world.sent
    assert "09:05–09:30" in message.text


async def test_free_slot_button_reschedules_a_passed_slot(world):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.tick(at(9, 1))
    [message] = world.sent

    # 추천한 칸(09:15)은 지났다. 알림 구간 안에서 보려고 분 경계 30초 전에 누른다.
    clicked = at(10, 7) - timedelta(seconds=30)
    outcome = await world.click(message, "slot", clicked)
    assert outcome.reply.kind == "update", outcome.reply.message.text
    [(start, end)] = await world.sql(
        "SELECT start_time, end_time FROM todos WHERE id = 'todo_c1'"
    )
    assert start == at(10, 7) and end - start == timedelta(minutes=60)
    assert "10:07" in outcome.reply.message.text
    assert world.fakes.publisher_.events == []  # 발행은 HTTP 계층이 커밋 뒤에

    await world.only(schedule_enabled=True)
    await world.todo("todo_c_control", "대조군", at(10, 7))
    await world.tick(clicked + timedelta(seconds=15))  # 10:07 시작이 알림 대상인 시각
    [reminder] = world.sent
    assert "대조군" in reminder.text and "문서 정리" not in reminder.text


@pytest.mark.parametrize(
    ("clicked", "blocker", "expected"),
    [(at(10, 7), at(10, 15), "다른 일정"), (at(17, 50), None, "일하는 시간")],
)
async def test_passed_slot_is_refused_when_it_overlaps_or_runs_over(
    world, clicked, blocker, expected
):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.tick(at(9, 1))
    [message] = world.sent
    if blocker:
        await world.todo("todo_block", "급한 회의", blocker)
    outcome = await world.click(message, "slot", clicked)
    assert outcome.reply.kind == "private" and expected in outcome.reply.message.text
    [(start,)] = await world.sql("SELECT start_time FROM todos WHERE id = 'todo_c1'")
    assert start is None


async def test_app_suggestions_are_unchanged_by_the_messenger_pick(world):
    """메신저가 하나만 저장·기록한 뒤에도 앱 목록은 메신저를 안 쓴 사용자와 같다."""
    await world.only(free_slot_enabled=True)
    for user in (_USER, _OTHER):
        for i, title in enumerate(("문서 정리", "메일 답장", "영수증 정리")):
            await world.todo(f"todo_{user}_{i}", title, user=user)
        await world.todo(f"todo_{user}_old", "밀린 일", day=date(2027, 2, 26), user=user)
    await world.tick(at(9, 1))
    assert len(world.sent) == 1
    [(stored,)] = await world.sql(
        "SELECT count(*) FROM ai_suggestions WHERE user_id = :u", u=_USER
    )
    assert stored == 1

    async def app_view(user):
        found = await world.get(
            GetSuggestionsUseCase, lambda uc: uc.execute(user, _DAY, now=at(9, 2))
        )
        return [(s.kind, s.payload["title"], s.payload["slot"]) for s in found]

    assert await app_view(_USER) == await app_view(_OTHER)


# ── 3. 회고 알림 ─────────────────────────────────────────────────────────


def _proposing_turns(world: World, commits_own: bool = True, draft: str = "회의를 마쳤다"):
    world.fakes.commits.rows = [
        {"date": "2027-03-01", "repository": "me/app", "message": "fix bug", "own": commits_own}
    ]
    world.fakes.model.turns = [
        ModelTurn(
            text=None,
            calls=(ToolCall("list_commits", {"from": "2027-03-01", "to": "2027-03-01"}),),
        ),
        ModelTurn(
            text=None,
            calls=(
                ToolCall(
                    "propose_retro_draft",
                    {
                        "summary": "초안",
                        "date": "2027-03-01",
                        "type": "daily",
                        "sections": [{"heading": "오늘 한 일", "body": draft}],
                        "skip_quote": "질문 없이",
                    },
                ),
                ToolCall(
                    "propose_todos",
                    {
                        "summary": "내일",
                        "items": [
                            {"title": "배포 확인", "date": "2027-03-02"},
                            {"title": "문서 쓰기", "date": "2027-03-02"},
                        ],
                    },
                ),
            ),
        ),
        ModelTurn(text="만들었어요", input_tokens=3, output_tokens=2),
    ]


async def _retro_reminder(world: World, now: datetime | None = None) -> OutMessage:
    now = now or at(21, 30)
    await world.tick(now)
    [delivery_id] = world.fakes.jobs.ids
    await chat_tasks.deliver_retro(world.container, delivery_id, world.fakes.redis, now)
    return world.sent[-1]


async def _todo_titles(world: World, day: str = "2027-03-02") -> list[str]:
    rows = await world.sql(
        "SELECT title FROM todos WHERE user_id = :u AND date_key = :d AND deleted_at IS NULL"
        " ORDER BY title",
        u=_USER, d=day,
    )  # fmt: skip
    return [r[0] for r in rows]


async def test_retro_is_not_sent_when_already_written_and_only_once(world):
    await world.only(retro_enabled=True)
    await world.sql(
        "INSERT INTO journal_entries (id, user_id, date_key, title, retro_type, content,"
        " created_at) VALUES ('entry_chat', :u, '2027-03-01', 't', 'daily', 'x', now())",
        u=_USER,
    )
    await world.tick(at(21, 30))
    await world.tick(at(21, 31))
    assert world.fakes.jobs.ids == [] and world.sent == []


async def test_retro_is_not_sent_when_written_while_waiting(world):
    await world.only(retro_enabled=True)
    await world.tick(at(21, 30))
    [delivery_id] = world.fakes.jobs.ids
    await world.sql(
        "INSERT INTO journal_entries (id, user_id, date_key, title, retro_type, content,"
        " created_at) VALUES ('entry_chat', :u, '2027-03-01', 't', 'daily', 'x', now())",
        u=_USER,
    )
    _proposing_turns(world)
    now = at(21, 31)
    await chat_tasks.deliver_retro(world.container, delivery_id, world.fakes.redis, now)
    await world.tick(at(21, 45))  # 유실 대비 재전송도 하지 않는다
    assert world.sent == []


async def test_retro_one_click_approve_and_undo(world):
    await world.only(retro_enabled=True)
    _proposing_turns(world)
    message = await _retro_reminder(world)
    await world.tick(at(21, 31))
    assert len(world.fakes.jobs.ids) == 1
    assert [b.action for b in message.buttons] == ["all", "pick", "add", "skip"]
    assert "회의를 마쳤다" in message.text and "배포 확인" in message.text
    assert "외부 데이터" not in message.text
    assert "list_commits" in world.fakes.model.tools[0]

    outcome = await world.click(message, "all", at(21, 40))
    assert outcome.reply.kind == "update" and "적용" in outcome.reply.message.text
    assert await _todo_titles(world) == ["문서 쓰기", "배포 확인"]
    assert outcome.changed.entry_ids and len(outcome.changed.todo_ids) == 2
    again = await world.click(message, "all", at(21, 41))
    assert again.reply.kind == "private"
    assert len(await _todo_titles(world)) == 2

    await world.click(message, "undo", at(21, 42))
    assert await _todo_titles(world) == []


async def test_retro_pick_applies_only_selected(world):
    await world.only(retro_enabled=True)
    _proposing_turns(world)
    message = await _retro_reminder(world)
    picker = await world.click(message, "pick", at(21, 40))
    options = dict((label, value) for value, label in picker.reply.message.select.options)
    chosen = next(v for k, v in options.items() if "문서 쓰기" in k)
    outcome = await world.click(message, "sel", at(21, 41), values=[chosen])
    assert await _todo_titles(world) == ["문서 쓰기"]
    assert outcome.edit_original is not None
    [(entries,)] = await world.sql(
        "SELECT count(*) FROM journal_entries WHERE user_id = :u", u=_USER
    )
    assert entries == 0


@pytest.mark.parametrize(("own", "draft"), [(False, "짧은 초안"), (True, "가" * 1500)])
async def test_retro_needs_second_confirm_for_unverified_or_cut_content(world, own, draft):
    await world.only(retro_enabled=True)
    _proposing_turns(world, commits_own=own, draft=draft)
    message = await _retro_reminder(world)
    first = await world.click(message, "all", at(21, 40))
    assert first.reply.kind == "private"
    assert [b.action for b in first.reply.message.buttons] == ["confirm"]
    assert await _todo_titles(world) == []
    done = await world.click(
        message, "confirm", at(21, 41), index=first.reply.message.buttons[0].index
    )
    assert done.reply.kind == "update"
    assert len(await _todo_titles(world)) == 2
    assert await _todo_origins(world) == {"ai_tainted"}  # 두 번째 확인을 거친 것


async def test_usage_exceeded_sends_a_short_message(world):
    await world.only(retro_enabled=True)

    async def spend(usage: AiUsageService) -> None:
        with pytest.raises(AiUsageLimitExceededException):
            for _ in range(10_000):
                await usage.reserve(_USER)

    # 한도를 넘긴 요청의 트랜잭션은 예외를 여기서 잡으므로 커밋된다 — 사용량은 한도에 닿아 있다.
    await world.get(AiUsageService, spend)
    message = await _retro_reminder(world)
    assert "아직 안 썼어요" in message.text
    assert [b.action for b in message.buttons] == ["add", ""]
    assert world.fakes.model.tools == []


async def test_model_failure_and_dead_job_still_send_the_short_message(world):
    await world.only(retro_enabled=True)
    world.fakes.model.turns = []  # 모델 호출이 터진다
    message = await _retro_reminder(world)
    assert "아직 안 썼어요" in message.text and message.buttons[0].action == "add"

    # 선점만 하고 작업이 사라진 경우 — 10분 뒤 tick 이 보낸다.
    await world.tick(at(21, 30, day=2))
    assert len(world.sent) == 1
    await world.tick(at(21, 41, day=2))
    assert len(world.sent) == 2 and "아직 안 썼어요" in world.sent[-1].text


async def test_retro_postponed_past_midnight_keeps_its_date(world):
    await world.settings(quiet_hours=QuietHours(enabled=True, start="21:00", end="07:00"))
    await world.only(retro_enabled=True)
    _proposing_turns(world)
    await world.tick(at(21, 30))
    assert world.fakes.jobs.ids == []  # 방해 금지 — 미룸
    message = await _retro_reminder(world, at(7, 1, day=2))
    assert "회의를 마쳤다" in message.text
    # 자정이 지났으니 '오늘/내일' 대신 날짜로.
    assert message.text.startswith("3/1 회고를") and "3/2 할 일로" in message.text
    assert "내일" not in message.text and "오늘 회고" not in message.text
    [(sent_date,)] = await world.sql(
        "SELECT retro_sent_date FROM chat_connections WHERE user_id = :u", u=_USER
    )
    assert sent_date == _DAY

    # 직접 추가의 빈 날짜는 누른 때의 내일.
    modal = await world.click(message, "add", at(7, 5, day=2))
    assert modal.reply.kind == "modal"
    added = await world.click(
        message, "addm", at(7, 6, day=2), fields={"title": "장보기", "date": ""}
    )
    assert "2027-03-03" in added.reply.message.text
    assert await _todo_titles(world, "2027-03-03") == ["장보기"]
    await world.click(added.reply.message, "undoadd", at(7, 7, day=2), index=0)
    assert await _todo_titles(world, "2027-03-03") == []


async def test_disconnect_removes_records(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    await world.get(ChatConnectionsUseCase, lambda uc: uc.disconnect(_USER, "discord"))
    for table in ("chat_connections", "chat_deliveries", "chat_reminder_claims"):
        [(count,)] = await world.sql(f"SELECT count(*) FROM {table}")
        assert count == 0, table
    outcome = await world.click(world.sent[0], "done", at(13, 55), index=0)
    assert outcome.reply.kind == "private"


async def test_quiet_hours_drop_the_free_slot_suggestion(world):
    await world.settings(quiet_hours=QuietHours(enabled=True, start="08:00", end="10:00"))
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.tick(at(9, 1))
    await world.tick(at(10, 1))  # 끝난 뒤에 몰아 보내지 않는다
    assert world.sent == []


async def test_account_deletion_removes_chat_records(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    current = UserContext(_USER, f"{_USER}@example.invalid", time.time())
    await world.get(DeleteAccountUseCase, lambda uc: uc.execute(current, current.email))
    for table in ("chat_connections", "chat_deliveries", "chat_reminder_claims"):
        [(count,)] = await world.sql(f"SELECT count(*) FROM {table}")
        assert count == 0, table


# ── HTTP ────────────────────────────────────────────────────────────────


async def test_interactions_endpoint_signature_ping_and_publish_after_commit(world, monkeypatch):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    delivery_id = world.sent[0].delivery_id

    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(
        get_settings().discord, "public_key", key.public_key().public_bytes_raw().hex()
    )
    container = make_async_container(
        AppProvider(), RequestProvider(), CalendarsProvider(), AiProvider(), DataProvider(),
        ChatProvider(),
        TodoProvider(),
        AuthProvider(), HttpSessionProvider(), world.fakes,
    )  # fmt: skip
    api = FastAPI()
    setup_dishka(container, app=api)
    api.include_router(chat_router, prefix="/api/v1")

    def signed(body: dict, age: int = 0) -> dict:
        raw = json.dumps(body).encode()
        ts = str(int(time.time()) - age)
        headers = {
            "X-Signature-Ed25519": key.sign(ts.encode() + raw).hex(),
            "X-Signature-Timestamp": ts,
        }
        return {"content": raw, "headers": headers}

    url = "/api/v1/chat/discord/interactions"
    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
        assert (await client.post(url, json={"type": 1})).status_code == 401
        assert (await client.post(url, **signed({"type": 1}, age=400))).status_code == 401
        tampered = signed({"type": 1})
        tampered["content"] = b'{"type": 2}'
        assert (await client.post(url, **tampered)).status_code == 401
        huge = signed({"type": 1, "pad": "x" * 70_000})
        assert (await client.post(url, **huge)).status_code == 401
        assert (await client.post(url, **signed({"type": 1}))).json() == {"type": 1}

        click = {
            "id": "http-1",
            "type": 3,
            "user": {"id": _DISCORD},
            "data": {"custom_id": f"chat:done:{delivery_id}:0"},
        }
        response = await client.post(url, **signed(click))
        assert response.status_code == 200 and response.json()["type"] == 7
        user_id, change, seen_statuses = world.fakes.publisher_.events[-1]
        assert user_id == _USER and change.todo_ids == ["todo_c1"]
        assert seen_statuses == ["done"]  # 발행 시점에 이미 커밋됨

        callback = await client.get(
            "/api/v1/chat/discord/callback", params={"code": "c", "state": "nope"}
        )
        assert callback.status_code == 400 and "CHAT_OAUTH_FAILED" in callback.text
    await container.close()


# ── 검증에서 나온 항목 ────────────────────────────────────────────────────


async def _todo_origins(world: World) -> set[str | None]:
    rows = await world.sql(
        "SELECT external_origin FROM todos WHERE user_id = :u AND deleted_at IS NULL", u=_USER
    )
    return {r[0] for r in rows}


async def _recurring(world: World, todo_id: str, title: str, start: datetime | None) -> None:
    await world.todo(todo_id, title, start)
    await world.sql(
        "UPDATE todos SET recurrence_rule = CAST(:r AS jsonb) WHERE id = :id",
        r=json.dumps({"unit": "day", "interval": 1}),
        id=todo_id,
    )


async def test_an_old_confirm_dialog_applies_nothing(world):
    await world.only(retro_enabled=True)
    _proposing_turns(world, commits_own=False)
    message = await _retro_reminder(world)
    picker = await world.click(message, "pick", at(21, 40))
    options = dict((label, value) for value, label in picker.reply.message.select.options)
    first_pick = next(v for k, v in options.items() if "배포 확인" in k)
    second_pick = next(v for k, v in options.items() if "문서 쓰기" in k)
    first = await world.click(message, "sel", at(21, 41), values=[first_pick])
    second = await world.click(message, "sel", at(21, 42), values=[second_pick])
    old, new = first.reply.message.buttons[0], second.reply.message.buttons[0]
    assert old.index != new.index

    stale = await world.click(message, "confirm", at(21, 43), index=old.index)
    assert stale.reply.kind == "private" and await _todo_titles(world) == []
    await world.click(message, "confirm", at(21, 44), index=new.index)
    assert await _todo_titles(world) == ["문서 쓰기"]


@pytest.mark.parametrize("scope", ["this", "following", "plain"])
async def test_done_does_not_revive_a_deleted_occurrence(world, scope):
    await world.only(schedule_enabled=True)
    if scope == "plain":
        await world.todo("todo_c1", "아침 운동", at(7, day=2), day=date(2027, 3, 2))
    else:
        await _recurring(world, "todo_c1", "아침 운동", at(7))
    await world.tick(at(6, 50, day=2))
    [message] = world.sent
    todo_id = "todo_c1" if scope == "plain" else "todo_c1::2027-03-02"
    await world.get(
        DeleteTodoUseCase,
        lambda uc: uc.execute(todo_id, _USER, "this" if scope == "plain" else scope),
    )

    outcome = await world.click(message, "done", at(6, 51, day=2), index=0)

    assert outcome.reply.kind == "private" and "지워졌어요" in outcome.reply.message.text
    rows = await world.sql(
        "SELECT status FROM todos WHERE user_id = :u AND status = 'done'", u=_USER
    )
    assert rows == [] and outcome.changed is None


async def test_done_on_an_already_done_todo_only_updates_the_message(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))
    await world.tick(at(13, 50))
    [message] = world.sent
    await world.sql("UPDATE todos SET status = 'done' WHERE id = 'todo_c1'")
    outcome = await world.click(message, "done", at(13, 52), index=0)
    assert outcome.reply.kind == "update" and "끝냄" in outcome.reply.message.text
    assert outcome.changed is None


async def test_slot_time_set_on_a_recurring_todo_is_not_reminded(world):
    await world.only(free_slot_enabled=True)
    await _recurring(world, "todo_c1", "문서 정리", None)
    await world.tick(at(9, 1))
    [message] = world.sent
    outcome = await world.click(message, "slot", at(9, 1))
    assert outcome.reply.kind == "update", outcome.reply.message.text
    await world.only(schedule_enabled=True)
    await world.tick(at(9, 2))  # 09:05 시작이 알림 대상인 시각
    assert world.sent == []


async def test_move_to_today_clicked_the_next_day_moves_to_that_day(world):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c_old", "밀린 일", day=date(2027, 2, 26))
    await world.tick(at(9, 1))
    [message] = world.sent
    outcome = await world.click(message, "slot", at(9, 0, day=2))
    assert outcome.reply.kind == "update" and "오늘로" in outcome.reply.message.text
    [(day,)] = await world.sql("SELECT date_key FROM todos WHERE id = 'todo_c_old'")
    assert day == "2027-03-02" and "2027-03-02" in outcome.changed.date_keys


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE todos SET status = 'done' WHERE id = 'todo_c1'",
        "UPDATE todos SET start_time = '2027-03-01T06:00:00Z',"
        " end_time = '2027-03-01T07:00:00Z', timezone = 'Asia/Seoul' WHERE id = 'todo_c1'",
        "UPDATE todos SET date_key = '2027-03-05' WHERE id = 'todo_c1'",
    ],
)
async def test_old_slot_button_keeps_what_the_user_changed(world, change):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.tick(at(9, 1))
    [message] = world.sent
    await world.sql(change)
    query = "SELECT status, date_key, start_time, end_time FROM todos WHERE id = 'todo_c1'"
    before = await world.sql(query)
    outcome = await world.click(message, "slot", at(9, 5))
    assert outcome.reply.kind == "private" and "이미 처리" in outcome.reply.message.text
    assert await world.sql(query) == before


@pytest.mark.parametrize("delay", [0, 4])
@pytest.mark.parametrize(("gap", "end"), [(30, (9, 30)), (45, (9, 45)), (60, (10, 0))])
async def test_short_gap_gets_a_shorter_suggestion_that_applies_as_shown(world, gap, end, delay):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")  # 기본 길이 60분
    await world.todo("todo_block", "회의", at(9) + timedelta(minutes=gap), minutes=30)
    await world.tick(at(9, delay))  # 구간이 시작되고 0~4분 뒤
    [message] = world.sent
    shown = f"09:05–{end[0]:02d}:{end[1]:02d}"  # 30분 구간이면 25분
    assert shown in message.text
    # 그사이 앱이 추천을 다시 계산해(기본 길이) 저장해도 메시지의 시각이 적용된다.
    await world.get(GetSuggestionsUseCase, lambda uc: uc.execute(_USER, _DAY, now=at(9, 5)))
    outcome = await world.click(message, "slot", at(9, 5))
    assert outcome.reply.kind == "update", outcome.reply.message.text
    assert shown in outcome.reply.message.text
    [(start, stop)] = await world.sql(
        "SELECT start_time, end_time FROM todos WHERE id = 'todo_c1'"
    )
    assert (start, stop) == (at(9, 5), at(*end))


async def test_late_click_on_a_shortened_slot_stays_inside_the_gap(world):
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.todo("todo_block", "회의", at(10), minutes=30)
    await world.tick(at(9, 3))
    [message] = world.sent
    outcome = await world.click(message, "slot", at(9, 20))
    assert "09:20–10:00" in outcome.reply.message.text, outcome.reply.message.text


async def test_click_while_sending_is_kept(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(14))

    async def press(message: OutMessage) -> None:
        await world.click(message, "done", at(13, 50), index=0, interaction_id="early")

    world.fakes.messenger_.during_send = press
    await world.tick(at(13, 50))
    [(payload, handled, message_id)] = await world.sql(
        "SELECT payload, handled_interaction_ids, message_id FROM chat_deliveries"
    )
    assert payload["todos"][0]["done"] is True and list(handled) == ["early"]
    assert message_id == "msg-1"


async def test_a_temporary_send_failure_moves_on_to_the_next_batch(world):
    await world.only(schedule_enabled=True)
    await world.todo("todo_c1", "회의", at(13, 55))
    await world.todo("todo_c2", "배포", at(14))
    world.fakes.messenger_.fail_next = 1
    await world.tick(at(13, 50))
    [message] = world.sent
    assert "배포" in message.text


async def test_concurrent_clicks_apply_once(world):
    await world.only(retro_enabled=True)
    _proposing_turns(world)
    message = await _retro_reminder(world)
    outcomes = await asyncio.gather(
        *(world.click(message, "all", at(21, 40)) for _ in range(3))
    )
    assert sorted(o.reply.kind for o in outcomes) == ["private", "private", "update"]
    assert await _todo_titles(world) == ["문서 쓰기", "배포 확인"]


async def test_concurrent_ticks_send_each_message_once(world):
    await world.only(schedule_enabled=True, free_slot_enabled=True, retro_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    await world.todo("todo_c2", "회의", at(9, 45))
    await asyncio.gather(*(world.tick(at(9, 40)) for _ in range(3)))
    assert len(world.sent) == 1  # 일정 알림
    await world.sql("DELETE FROM todos WHERE id = 'todo_c2'")
    await asyncio.gather(*(world.tick(at(9, 1)) for _ in range(3)))
    assert len(world.sent) == 2  # 빈 시간 추천
    await asyncio.gather(*(world.tick(at(21, 30)) for _ in range(3)))
    assert len(world.fakes.jobs.ids) == 1


def _reading_turns(world: World) -> None:
    world.fakes.model.turns = [
        ModelTurn(
            text=None,
            calls=(
                ToolCall("list_todos", {"from": "2027-03-02", "to": "2027-03-02"}),
                ToolCall("read_retro", {"date": "2027-03-01", "type": "daily"}),
            ),
        ),
        ModelTurn(
            text=None,
            calls=(
                ToolCall(
                    "propose_todos",
                    {"summary": "내일", "items": [{"title": "후속", "date": "2027-03-03"}]},
                ),
            ),
        ),
        ModelTurn(text="ok"),
    ]


async def test_next_evening_reads_what_was_approved_in_one_click(world):
    await world.only(retro_enabled=True)
    _proposing_turns(world, draft="어제의 회고 본문")
    message = await _retro_reminder(world)
    await world.click(message, "all", at(21, 40))
    assert await _todo_origins(world) == {"ai_commit"}
    [(entry_origin,)] = await world.sql(
        "SELECT external_origin FROM journal_entries WHERE user_id = :u", u=_USER
    )
    assert entry_origin == "ai_commit"
    await world.todo("todo_tainted", "감춰야 할 일", day=date(2027, 3, 2))
    await world.sql("UPDATE todos SET external_origin = 'ai_tainted' WHERE id = 'todo_tainted'")

    _reading_turns(world)
    world.fakes.model.histories.clear()
    world.fakes.jobs.ids.clear()
    await _retro_reminder(world, at(21, 30, day=2))

    seen = world.fakes.model.histories[1]  # 읽기 도구의 결과
    assert "배포 확인" in seen and "문서 쓰기" in seen and "어제의 회고 본문" in seen
    assert "감춰야 할 일" not in seen
    [(payload,)] = await world.sql(
        "SELECT payload FROM ai_proposals WHERE user_id = :u AND status = 'pending'", u=_USER
    )
    assert "ai_commit" in payload["provenance"]["sources"]


async def test_app_apply_of_the_same_proposal_stays_tainted(world):
    """앱의 apply 규칙과 출처는 그대로 — commit_origin 은 메신저만 넘긴다."""
    await world.only(retro_enabled=True)
    _proposing_turns(world)
    await _retro_reminder(world)
    [(proposal_id,)] = await world.sql(
        "SELECT id FROM ai_proposals WHERE user_id = :u AND kind = 'add'", u=_USER
    )
    with pytest.raises(AiProposalConfirmRequiredException):
        await world.get(ProposalsUseCase, lambda uc: uc.apply(_USER, proposal_id, None))
    await world.get(
        ProposalsUseCase,
        lambda uc: uc.apply(_USER, proposal_id, None, confirm_untrusted=True),
    )
    assert await _todo_origins(world) == {"ai_tainted"}


async def test_todo_origin_only_moves_to_lower_trust(world):
    await world.todo("todo_c1", "a")
    origin = "SELECT external_origin FROM todos WHERE id = 'todo_c1'"

    async def mark(value: str):
        await world.get(ITodoRepository, lambda r: r.set_external_origin("todo_c1", _USER, value))
        return (await world.sql(origin))[0][0]

    assert await mark("ai_commit") == "ai_commit"
    assert await mark("ai_tainted") == "ai_tainted"
    assert await mark("ai_commit") == "ai_tainted"


async def _app_card(world: World) -> str:
    """앱이 09:00–10:00 칸을 보여 준 상태. 추천 id 를 돌려준다."""
    await world.only(free_slot_enabled=True)
    await world.todo("todo_c1", "문서 정리")
    [card] = await world.get(
        GetSuggestionsUseCase, lambda uc: uc.execute(_USER, _DAY, now=at(8, 50))
    )
    assert datetime.fromisoformat(card.payload["slot"]["start"]) == at(9)
    return card.id


async def _app_apply(world: World, suggestion_id: str) -> tuple[datetime, datetime]:
    await world.get(
        ApplySuggestionUseCase, lambda uc: uc.execute(_USER, suggestion_id, now=at(9))
    )
    [(start, end)] = await world.sql(
        "SELECT start_time, end_time FROM todos WHERE id = 'todo_c1'"
    )
    return start, end


async def test_app_card_time_survives_the_messenger_suggestion(world):
    card = await _app_card(world)
    await world.tick(at(9, 1))
    assert "09:05–10:05" in world.sent[0].text
    assert await _app_apply(world, card) == (at(9), at(10))


async def test_app_card_time_survives_a_messenger_apply_and_undo(world):
    card = await _app_card(world)
    await world.tick(at(9, 1))
    [message] = world.sent
    await world.click(message, "slot", at(9, 2))
    [(status, start)] = await world.sql(
        "SELECT s.status, t.start_time FROM ai_suggestions s, todos t"
        " WHERE s.id = :s AND t.id = 'todo_c1'",
        s=card,
    )
    assert (status, start) == ("applied", at(9, 5))  # 앱 추천에 반영
    await world.click(message, "slotundo", at(9, 3))
    [(status, start)] = await world.sql(
        "SELECT s.status, t.start_time FROM ai_suggestions s, todos t"
        " WHERE s.id = :s AND t.id = 'todo_c1'",
        s=card,
    )
    assert (status, start) == ("shown", None)
    assert await _app_apply(world, card) == (at(9), at(10))


async def test_messenger_skip_is_reflected_in_the_app(world):
    card = await _app_card(world)
    await world.tick(at(9, 1))
    await world.click(world.sent[0], "skip", at(9, 2))
    [(status,)] = await world.sql("SELECT status FROM ai_suggestions WHERE id = :s", s=card)
    assert status == "dismissed"
