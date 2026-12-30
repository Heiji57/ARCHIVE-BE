"""AI 대화와 제안(5b) — 가짜 모델로 실제 도구 루프를 돌리고, 제안 적용·되돌리기를 실제 DB 에서.

- 읽기 도구는 바로, 쓰기는 제안으로만 — 차례가 끝나도 할 일은 그대로다.
- 진행은 step / proposal / delta 이벤트로 흐르고, 답 메시지가 저장되고, 사용량이 쌓인다.
- 적용 전에 대상이 바뀌었으면 AI_PROPOSAL_STALE. 되돌리기는 적용 뒤 사용자가 고친 항목을 건너뛴다.
- 설정에서 끈 출처의 도구는 모델에게 넘기지 않고, 불러도 오류 결과만 돌려준다.
"""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.application.services.agent import AgentContext, run_turn
from app.ai.application.use_cases.conversations import (
    ConversationsUseCase,
    MessageNotYetVisibleError,
    PostMessageUseCase,
    RunAiTurnUseCase,
)
from app.ai.application.use_cases.proposals import ProposalsUseCase
from app.ai.application.use_cases.usage import AiUsageService
from app.ai.domain.exceptions.exceptions import (
    AiProposalAlreadyAppliedException,
    AiProposalConfirmRequiredException,
    AiProposalStaleException,
)
from app.ai.domain.models.agent import ModelTurn, ToolCall
from app.ai.infrastructure.adapters.retro_adapter import RetroAdapter
from app.ai.infrastructure.adapters.todo_adapter import TodoAdapter
from app.ai.infrastructure.persistence.repositories.conversation_repo import (
    ConversationRepository,
    ProposalRepository,
)
from app.ai.infrastructure.persistence.repositories.suggestion_repo import AiUsageRepository
from app.calendars.infrastructure.persistence.repositories.calendar_repo import CalendarRepository
from app.retrospective.application.use_cases.create_entry import CreateEntryUseCase
from app.retrospective.application.use_cases.delete_entry import DeleteEntryUseCase
from app.retrospective.application.use_cases.entry_trash import EntryTrashUseCase
from app.retrospective.application.use_cases.upsert_entry import UpsertEntryUseCase
from app.retrospective.infrastructure.persistence.repositories.journal_entry_repo import (
    JournalEntryRepository,
)
from app.retrospective.infrastructure.persistence.repositories.retro_template_repo import (
    RetroTemplateRepository,
)
from app.settings.domain.models.user_settings import UserSettings
from app.settings.infrastructure.persistence.repositories.user_settings_repo import (
    UserSettingsRepository,
)
from app.todo.application.use_cases.batch_update_todos import BatchUpdateTodosUseCase
from app.todo.application.use_cases.create_todo import CreateTodoUseCase
from app.todo.application.use_cases.delete_todo import DeleteTodoUseCase
from app.todo.application.use_cases.update_todo import UpdateTodoUseCase
from app.todo.infrastructure.persistence.repositories.calendar_delete_outbox_repo import (
    CalendarDeleteOutboxRepository,
)
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository
from app.topic.infrastructure.persistence.repositories.chunk_repo import (
    EntryChunkRepository,
    TodoEmbeddingRepository,
)
from app.user.infrastructure.persistence.repositories.user_repo import UserRepository

_USER = "usr_redesign_chat"


class _Queue:
    async def enqueue(self, *a):
        pass


class _NoCommits:
    async def messages_on(self, user_id, day):
        return []

    async def list_range(self, user_id, a, b):
        return []


class _Sink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def emit(self, event):
        self.events.append(event)


class _ScriptedModel:
    """차례마다 정해 둔 응답을 돌려주고, 받은 도구 목록·기록을 남긴다."""

    def __init__(self, turns: list[ModelTurn]) -> None:
        self._turns = turns
        self.seen_tools: list[list[str]] = []
        self.seen_history: list[list] = []
        self.seen_system: list[str] = []

    async def generate(self, system, history, tools):
        self.seen_system.append(system)
        self.seen_tools.append([t.name for t in tools])
        self.seen_history.append(list(history))
        return self._turns.pop(0)


@pytest.fixture
async def factory():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            if await s.scalar(text("SELECT to_regclass('public.ai_proposals')")) is None:
                pytest.skip("TEST_DATABASE_URL 의 DB 가 최신 마이그레이션이 아니다")
    except OSError:
        pytest.skip("test DB unavailable")
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
        await s.execute(
            text(
                "INSERT INTO users (id, email, created_at, country, timezone)"
                " VALUES (:id, 'chat@example.invalid', now(), 'KR', 'Asia/Seoul')"
            ),
            {"id": _USER},
        )
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, created_at, tags)"
                " VALUES ('todo_chat_1', :u, '기획서 정리', 'not-start', '2026-11-16', now(), '{}')"
            ),
            {"u": _USER},
        )
    yield f
    async with f.begin() as s:
        await s.execute(text("DELETE FROM users WHERE id = :id"), {"id": _USER})
    await engine.dispose()


def _todo_port(s) -> TodoAdapter:
    repo, cal = TodoRepository(s), CalendarRepository(s)
    return TodoAdapter(
        repo,
        BatchUpdateTodosUseCase(repo, UpdateTodoUseCase(repo, cal)),
        _Queue(),  # type: ignore[arg-type]
        CreateTodoUseCase(repo, UserSettingsRepository(s), cal),
        DeleteTodoUseCase(repo),
        TodoEmbeddingRepository(s),
        None,  # type: ignore[arg-type]  # 휴지통 되살리기 — 이 테스트에선 안 씀
        None,  # type: ignore[arg-type]  # 행동 학습 알림 — 이 테스트에선 안 씀
        CalendarDeleteOutboxRepository(s),
    )


def _retro_port(s) -> RetroAdapter:
    entries = JournalEntryRepository(s)
    return RetroAdapter(
        entries,
        CreateEntryUseCase(entries, UserSettingsRepository(s)),
        DeleteEntryUseCase(entries),
        _Queue(),  # type: ignore[arg-type]
        UpsertEntryUseCase(entries, UserSettingsRepository(s)),
        RetroTemplateRepository(s),
        UserSettingsRepository(s),
        EntryTrashUseCase(entries, EntryChunkRepository(s)),
    )


class _ForgetSpy:
    def __init__(self):
        self.calls = []

    async def forget_source(self, user_id, source, todo_ids=None):
        self.calls.append((user_id, source, todo_ids))


def _usage(s) -> AiUsageService:
    return AiUsageService(AiUsageRepository(s), UserRepository(s), 50, 1000)


def _proposals(s, learning=None) -> ProposalsUseCase:
    from app.ai.application.services.learning import LearningService
    from app.ai.infrastructure.persistence.repositories.ai_settings_repo import (
        AiSettingsRepository,
    )
    from app.ai.infrastructure.persistence.repositories.learning_repo import BehaviorRepository

    learning = learning or LearningService(BehaviorRepository(s), AiSettingsRepository(s))
    return ProposalsUseCase(ProposalRepository(s), _todo_port(s), _retro_port(s), learning)


_MOVE = ToolCall(
    "propose_moves",
    {
        "summary": "기획서를 내일 오후로 옮길게요",
        "items": [
            {"todo_id": "todo_chat_1", "date": "2026-11-17", "start": "14:00", "end": "15:00"}
        ],
    },
)


def _draft_call(body: str, day: str = "2026-11-16") -> ToolCall:
    return ToolCall(
        "propose_retro_draft",
        {
            "summary": "초안이에요",
            "date": day,
            "type": "daily",
            "sections": [{"heading": "오늘 한 일", "body": body}],
            "skip_quote": "질문 없이",
        },
    )


async def _turn_with_move(s, model, text="기획서 내일로 옮겨줘") -> tuple:
    conv = await ConversationsUseCase(ConversationRepository(s)).create(_USER)
    msg = await PostMessageUseCase(ConversationRepository(s), _usage(s)).execute(
        _USER, conv.id, text, None
    )
    sink = _Sink()
    uc = RunAiTurnUseCase(
        ConversationRepository(s),
        ProposalRepository(s),
        _todo_port(s),
        _NoCommits(),
        _retro_port(s),
        model,
        _usage(s),
        UserSettingsRepository(s),
        UserRepository(s),
    )
    outcome, answer_id = await uc.execute(_USER, conv.id, sink, expect_message_id=msg.id)
    return conv, outcome, answer_id, sink


async def test_turn_reads_then_proposes_without_changing_data(factory):
    model = _ScriptedModel(
        [
            ModelTurn(
                text=None,
                calls=(ToolCall("list_todos", {"from": "2026-11-16", "to": "2026-11-17"}),),
            ),
            ModelTurn(text=None, calls=(_MOVE,)),
            ModelTurn(
                text="내일 오후 2시로 옮기는 제안을 만들었어요.", input_tokens=10, output_tokens=5
            ),
        ]
    )
    async with factory.begin() as s:
        conv, outcome, answer_id, sink = await _turn_with_move(s, model)
        types = [e["type"] for e in sink.events]
        assert types[0] == "step" and "proposal" in types and types[-1] == "delta"
        proposal = next(e for e in sink.events if e["type"] == "proposal")["proposal"]
        assert proposal["kind"] == "move" and proposal["status"] == "pending"
        item = proposal["items"][0]
        assert item["before"]["date_key"] == "2026-11-16"
        assert item["after"]["start_time"] == "2026-11-17T05:00:00+00:00"  # KST 14:00
        # 모델은 첫 차례에 도구 결과로 실제 할 일을 봤다
        tool_msg = model.seen_history[1][-1]
        assert tool_msg.results[0].payload["todos"][0]["id"] == "todo_chat_1"
        # 데이터는 그대로 — 제안일 뿐
        assert (await TodoRepository(s).find_by_id("todo_chat_1", _USER)).date_key == "2026-11-16"
        msgs = await ConversationsUseCase(ConversationRepository(s)).messages(_USER, conv.id)
        assert [m.role for m in msgs] == ["user", "assistant"] and msgs[-1].id == answer_id
        assert (await _usage(s).report(_USER)).day_used == 1


async def test_apply_and_undo_move(factory):
    model = _ScriptedModel([ModelTurn(text=None, calls=(_MOVE,)), ModelTurn(text="ok")])
    async with factory.begin() as s:
        _, outcome, _, _ = await _turn_with_move(s, model)
        pid = outcome.proposal_ids[0]
        applied = await _proposals(s).apply(_USER, pid, None)
        moved = await TodoRepository(s).find_by_id("todo_chat_1", _USER)
        assert moved.date_key == "2026-11-17" and moved.start_time is not None
        with pytest.raises(AiProposalAlreadyAppliedException):
            await _proposals(s).apply(_USER, pid, None)
        learning = _ForgetSpy()
        result = await _proposals(s, learning).undo(_USER, pid)
        assert result.skipped == [] and result.proposal.status == "undone"
        # 되돌린 항목이 적용 때 남긴 학습 기록을 지운다
        assert learning.calls == [(_USER, f"proposal:{pid}", ["todo_chat_1"])]
        back = await TodoRepository(s).find_by_id("todo_chat_1", _USER)
        assert back.date_key == "2026-11-16" and back.start_time is None
        assert applied.applied["i1"]["previous"]["date_key"] == "2026-11-16"


async def test_stale_proposal_is_rejected(factory):
    model = _ScriptedModel([ModelTurn(text=None, calls=(_MOVE,)), ModelTurn(text="ok")])
    async with factory.begin() as s:
        _, outcome, _, _ = await _turn_with_move(s, model)
        await s.execute(text("UPDATE todos SET date_key='2026-11-20' WHERE id='todo_chat_1'"))
        with pytest.raises(AiProposalStaleException) as ei:
            await _proposals(s).apply(_USER, outcome.proposal_ids[0], None)
        assert ei.value.details == [{"key": "i1", "todoId": "todo_chat_1"}]


async def test_undo_skips_items_the_user_changed_after_apply(factory):
    add = ToolCall(
        "propose_todos",
        {
            "summary": "두 개 넣을게요",
            "items": [
                {"title": "회의", "date": "2026-11-18", "start": "10:00"},
                {"title": "정리", "date": "2026-11-18"},
            ],
        },
    )
    model = _ScriptedModel([ModelTurn(text=None, calls=(add,)), ModelTurn(text="ok")])
    async with factory.begin() as s:
        _, outcome, _, _ = await _turn_with_move(s, model)
        pid = outcome.proposal_ids[0]
        applied = await _proposals(s).apply(_USER, pid, ["i1", "i2"])
        meeting = applied.applied["i1"]["todo_id"]
        tidy = applied.applied["i2"]["todo_id"]
        # 기본 길이(60분)로 끝 시각이 채워졌다
        created = await TodoRepository(s).find_by_id(meeting, _USER)
        assert (created.end_time - created.start_time).seconds == 3600
        await s.execute(text("UPDATE todos SET date_key='2026-11-19' WHERE id=:id"), {"id": tidy})
        result = await _proposals(s).undo(_USER, pid)
        assert result.skipped == ["i2"]
        assert await TodoRepository(s).find_by_id(meeting, _USER) is None
        assert await TodoRepository(s).find_by_id(tidy, _USER) is not None


async def test_retro_draft_apply_and_undo(factory):
    draft = _draft_call("오늘은 기획서를 정리했다.")
    model = _ScriptedModel([ModelTurn(text=None, calls=(draft,)), ModelTurn(text="ok")])
    async with factory.begin() as s:
        _, outcome, _, _ = await _turn_with_move(s, model, "질문 없이 회고 써줘")
        applied = await _proposals(s).apply(_USER, outcome.proposal_ids[0], None)
        entry_id = applied.applied["i1"]["entry_id"]
        assert (await JournalEntryRepository(s).find_by_id(entry_id, _USER)).content.startswith(
            "## 오늘 한 일\n\n오늘은 기획서를 정리했다."
        )
        day = date(2026, 11, 16)
        listed = await _retro_port(s).list_range(_USER, day, day)
        assert [(r["id"], r["date"], r["type"], r["origin"]) for r in listed] == [
            (entry_id, "2026-11-16", "daily", "user")
        ]
        await _proposals(s).undo(_USER, outcome.proposal_ids[0])
        assert await JournalEntryRepository(s).find_by_id(entry_id, _USER) is None
        assert await _retro_port(s).list_range(_USER, day, day) == []


async def test_tainted_retro_draft_needs_confirmation_and_keeps_its_origin(factory):
    """커밋을 읽은 차례의 회고 초안 — 확인 없이 적용하면 409, 확인하면 회고에 `ai_tainted` 가 남고
    사용자가 고쳐도 지워지지 않는다(이후 AI 차례가 외부 데이터로 읽는다)."""
    from app.ai.domain.models.conversation import Proposal

    day = date(2026, 11, 16)
    async with factory.begin() as s:
        proposal = await ProposalRepository(s).save(
            Proposal(
                id="prop_tainted_retro",
                user_id=_USER,
                conversation_id=None,
                kind="retro_draft",
                payload={
                    "summary": "초안",
                    "items": [
                        {
                            "key": "i1",
                            "todoId": None,
                            "title": day.isoformat(),
                            "before": None,
                            "after": {"date_key": day.isoformat(), "content": "커밋으로 쓴 글"},
                            "clash": [],
                        }
                    ],
                    "provenance": {
                        "tainted": True,
                        "sources": ["github"],
                        "flagged": 0,
                        "unattended": False,
                    },
                },
                created_at=datetime.now(UTC),
            )
        )
        with pytest.raises(AiProposalConfirmRequiredException):
            await _proposals(s).apply(_USER, proposal.id, None)
        applied = await _proposals(s).apply(_USER, proposal.id, None, confirm_untrusted=True)
        entry_id = applied.applied["i1"]["entry_id"]
        entries = JournalEntryRepository(s)
        entry = await entries.find_by_id(entry_id, _USER)
        assert entry is not None and entry.external_origin == "ai_tainted"
        await entries.save(replace(entry, content="내가 다시 쓴 글"))
        s.expire_all()  # 캐시가 아니라 DB 값을 본다 — merge 가 출처 컬럼을 건드리지 않았는지
        [listed] = await _retro_port(s).list_range(_USER, day, day)
        assert listed["origin"] == "ai_tainted"
        edited = await entries.find_by_id(entry_id, _USER)
        assert edited is not None and edited.content == "내가 다시 쓴 글"
        assert edited.external_origin == "ai_tainted"


async def test_turn_waits_until_user_message_is_visible(factory):
    async with factory.begin() as s:
        conv = await ConversationsUseCase(ConversationRepository(s)).create(_USER)
        uc = RunAiTurnUseCase(
            ConversationRepository(s),
            ProposalRepository(s),
            _todo_port(s),
            _NoCommits(),
            _retro_port(s),
            _ScriptedModel([]),
            _usage(s),
            UserSettingsRepository(s),
            UserRepository(s),
        )
        with pytest.raises(MessageNotYetVisibleError):
            await uc.execute(_USER, conv.id, _Sink(), expect_message_id="msg_not_committed")


async def test_disabled_source_tools_are_hidden_and_refused():
    from zoneinfo import ZoneInfo

    class _Never:
        async def list_range(self, *a):
            raise AssertionError("must not be called")

    model = _ScriptedModel(
        [
            ModelTurn(
                text=None,
                calls=(ToolCall("list_todos", {"from": "2026-11-16", "to": "2026-11-16"}),),
            ),
            ModelTurn(text="못 봐요"),
        ]
    )
    ctx = AgentContext(
        user_id=_USER,
        conversation_id=None,
        settings=UserSettings(user_id=_USER),
        tz=ZoneInfo("Asia/Seoul"),
        now=datetime(2026, 11, 16, 1, tzinfo=UTC),
        todos=_Never(),  # type: ignore[arg-type]
        commits=_NoCommits(),  # type: ignore[arg-type]
        retros=_Never(),  # type: ignore[arg-type]
        proposals=None,  # type: ignore[arg-type]
        sink=_Sink(),  # type: ignore[arg-type]
        enabled_sources=frozenset({"calendar", "github"}),
    )
    outcome = await run_turn(ctx, [], model)
    assert "list_todos" not in model.seen_tools[0] and "propose_todos" not in model.seen_tools[0]
    refused = model.seen_history[1][-1].results[0].payload
    assert "AI_TOOL_DISABLED" in refused["error"]
    assert outcome.text == "못 봐요"


# ── 리뷰 반영 ───────────────────────────────────────────────────────────────


def _bare_ctx(**kw):
    from zoneinfo import ZoneInfo

    base = dict(
        user_id=_USER,
        conversation_id=None,
        settings=UserSettings(user_id=_USER),
        tz=ZoneInfo("Asia/Seoul"),
        now=datetime(2026, 11, 16, 1, tzinfo=UTC),
        todos=None,
        commits=_NoCommits(),
        retros=None,
        proposals=None,
        sink=_Sink(),
    )
    base.update(kw)
    return AgentContext(**base)  # type: ignore[arg-type]


async def test_malformed_tool_args_return_error_not_crash():
    bad = ToolCall("propose_todos", {"summary": "x", "items": "회의 넣어줘"})
    model = _ScriptedModel([ModelTurn(text=None, calls=(bad,)), ModelTurn(text="다시 할게요")])
    outcome = await run_turn(_bare_ctx(), [], model)
    assert "error" in model.seen_history[1][-1].results[0].payload
    assert outcome.text == "다시 할게요"


async def test_last_step_is_forced_to_answer_in_text():
    from app.ai.application.services.agent import MAX_STEPS

    loop = ModelTurn(text=None, calls=(ToolCall("get_settings", {}),))
    model = _ScriptedModel([loop] * (MAX_STEPS - 1) + [ModelTurn(text="정리했어요")])
    outcome = await run_turn(_bare_ctx(), [], model)
    assert model.seen_tools[-1] == [] and outcome.text == "정리했어요"
    # 마지막 차례만 도구가 없다는 것을 지시문으로도 알린다 — 없는 도구 이름을 지어 부르지 않게.
    assert "final step" in model.seen_system[-1]
    assert "final step" not in model.seen_system[0]


async def test_tool_call_on_last_step_ends_with_exhausted_message():
    """도구를 넘기지 않은 마지막 차례에도 모델이 도구를 부르면(지어낸 이름 포함) 실행하지 않고,
    '구체적으로 말해 달라' 대신 범위를 나눠 달라는 문구로 끝낸다."""
    from app.ai.application.services.agent import MAX_STEPS

    loop = ModelTurn(text=None, calls=(ToolCall("get_settings", {}),))
    made_up = ModelTurn(text=None, calls=(ToolCall("propose_retrospective", {"date": "x"}),))
    model = _ScriptedModel([loop] * (MAX_STEPS - 1) + [made_up])
    outcome = await run_turn(_bare_ctx(), [], model)
    assert outcome.text == "한 번에 처리하기엔 범위가 넓었어요. 기간을 나눠 다시 요청해 주세요."
    assert outcome.tool_log[-1] == {
        "name": "propose_retrospective",
        "args": {"date": "x"},
        "ok": False,
    }


async def test_last_step_tool_call_after_a_proposal_keeps_proposed_message():
    """앞 차례에 제안을 만들었으면 마지막 차례에 도구를 불러도 '제안을 만들었어요' 로 끝낸다."""
    from app.ai.application.services.agent import MAX_STEPS

    proposals = _ListProposals()
    draft = ToolCall(
        "propose_todos", {"summary": "s", "items": [{"title": "글", "date": "2026-11-16"}]}
    )
    loop = ModelTurn(text=None, calls=(ToolCall("get_settings", {}),))
    model = _ScriptedModel(
        [ModelTurn(text=None, calls=(draft,))]
        + [loop] * (MAX_STEPS - 2)
        + [ModelTurn(text=None, calls=(ToolCall("get_settings", {}),))]
    )
    outcome = await run_turn(_bare_ctx(proposals=proposals), [], model)
    assert len(outcome.proposal_ids) == 1
    assert outcome.text == "제안을 만들었어요. 확인하고 적용해 주세요."


async def test_unknown_tool_error_lists_available_tools():
    made_up = ToolCall("propose_retrospective", {"date": "2026-11-16"})
    model = _ScriptedModel([ModelTurn(text=None, calls=(made_up,)), ModelTurn(text="고칠게요")])
    await run_turn(_bare_ctx(), [], model)
    error = model.seen_history[1][-1].results[0].payload["error"]
    assert "unknown tool propose_retrospective" in error
    assert "propose_retro_draft" in error and "list_retros" in error


class _ListProposals:
    def __init__(self) -> None:
        self.saved: list = []

    async def save(self, p):
        self.saved.append(p)
        return p


class _RangeRetros:
    async def list_range(self, user_id, start, end):
        return [
            {"id": "e1", "date": "2026-11-13", "type": "daily", "title": "13일"},
            {"id": "e2", "date": "2026-11-14", "type": "weekly", "title": "주간"},
            {"id": "e3", "date": "2026-11-15", "type": "daily", "title": "15일"},
        ]


async def test_list_retros_reports_days_without_daily_up_to_today():
    """오늘은 2026-11-16(Asia/Seoul). 주간 회고만 있는 날은 비어 있는 날이고,
    오늘 뒤는 세지 않는다."""
    call = ToolCall("list_retros", {"from": "2026-11-13", "to": "2026-11-20"})
    model = _ScriptedModel([ModelTurn(text=None, calls=(call,)), ModelTurn(text="ok")])
    outcome = await run_turn(_bare_ctx(retros=_RangeRetros()), [], model)
    payload = model.seen_history[1][-1].results[0].payload
    assert payload["days_without_daily"] == ["2026-11-14", "2026-11-16"]
    assert [r["id"] for r in payload["retros"]] == ["e1", "e2", "e3"]
    assert all(r["source"] == "user" for r in payload["retros"])
    assert outcome.tool_log[0]["ok"] is True


async def test_list_retros_future_range_has_no_empty_days():
    call = ToolCall("list_retros", {"from": "2026-11-20", "to": "2026-11-25"})
    model = _ScriptedModel([ModelTurn(text=None, calls=(call,)), ModelTurn(text="ok")])
    await run_turn(_bare_ctx(retros=_RangeRetros()), [], model)
    assert model.seen_history[1][-1].results[0].payload["days_without_daily"] == []


async def test_list_retros_rejects_too_long_range():
    call = ToolCall("list_retros", {"from": "2026-10-01", "to": "2026-11-16"})
    model = _ScriptedModel([ModelTurn(text=None, calls=(call,)), ModelTurn(text="ok")])
    await run_turn(_bare_ctx(retros=_RangeRetros()), [], model)
    assert "range must be" in model.seen_history[1][-1].results[0].payload["error"]


async def test_retro_undo_keeps_user_edits(factory):
    draft = _draft_call("초안 본문")
    model = _ScriptedModel([ModelTurn(text=None, calls=(draft,)), ModelTurn(text="ok")])
    async with factory.begin() as s:
        _, outcome, _, _ = await _turn_with_move(s, model, "질문 없이 회고 써줘")
        applied = await _proposals(s).apply(_USER, outcome.proposal_ids[0], None)
        entry_id = applied.applied["i1"]["entry_id"]
        await s.execute(
            text("UPDATE journal_entries SET content='내가 고친 글' WHERE id=:id"), {"id": entry_id}
        )
        result = await _proposals(s).undo(_USER, outcome.proposal_ids[0])
        assert result.skipped == ["i1"]
        assert (await JournalEntryRepository(s).find_by_id(entry_id, _USER)) is not None


async def test_virtual_slot_already_edited_makes_move_stale(factory):
    async with factory.begin() as s:
        await s.execute(
            text(
                "INSERT INTO todos (id, user_id, title, status, date_key, created_at, tags,"
                " recurrence_rule) VALUES ('todo_chat_base', :u, '매일', 'not-start',"
                " '2026-11-10', now(), '{}', '{\"unit\": \"day\", \"interval\": 1}')"
            ),
            {"u": _USER},
        )
        slot = "todo_chat_base::2026-11-16"
        move = ToolCall(
            "propose_moves", {"summary": "s", "items": [{"todo_id": slot, "date": "2026-11-18"}]}
        )
        model = _ScriptedModel([ModelTurn(text=None, calls=(move,)), ModelTurn(text="ok")])
        _, outcome, _, _ = await _turn_with_move(s, model)
        # 제안 뒤 사용자가 그 회차를 따로 옮겨 둠(예외 row)
        await _todo_port(s).apply_patch(_USER, slot, {"date_key": "2026-11-20"})
        with pytest.raises(AiProposalStaleException):
            await _proposals(s).apply(_USER, outcome.proposal_ids[0], None)


class _SaveHookRepo(ConversationRepository):
    """대화 행을 저장한 직후 `hook` 을 돌린다 — 워커가 대화 행을 잠근 순간을 재현한다."""

    def __init__(self, session, hook) -> None:
        super().__init__(session)
        self._hook = hook

    async def save(self, conversation):
        saved = await super().save(conversation)
        await self._session.flush()  # merge 는 미뤄진다 — 여기서 UPDATE 로 행을 잠근다
        await self._hook()
        return saved


async def test_turn_and_concurrent_post_do_not_deadlock(factory):
    """워커가 차례를 마무리하는 사이 같은 대화에 메시지를 보내도 교착하지 않는다.

    POST 는 사용량 행 → 대화 행 순으로 잠근다. 워커가 반대 순서(대화 행 → 사용량 행)면
    둘이 서로를 기다려 DeadlockDetectedError 가 났다.
    """
    import asyncio

    async with factory.begin() as s:
        conv = await ConversationsUseCase(ConversationRepository(s)).create(_USER)
        msg = await PostMessageUseCase(ConversationRepository(s), _usage(s)).execute(
            _USER, conv.id, "첫 메시지", None
        )

    async def post_second() -> str:
        async with factory.begin() as s:
            m = await PostMessageUseCase(ConversationRepository(s), _usage(s)).execute(
                _USER, conv.id, "두 번째", None
            )
            return m.id

    post_task: asyncio.Task | None = None

    async def start_post_while_holding_conversation() -> None:
        nonlocal post_task
        post_task = asyncio.create_task(post_second())
        await asyncio.sleep(0.5)  # POST 가 잠금을 잡을 시간

    async with factory.begin() as s:
        uc = RunAiTurnUseCase(
            _SaveHookRepo(s, start_post_while_holding_conversation),
            ProposalRepository(s),
            _todo_port(s),
            _NoCommits(),
            _retro_port(s),
            _ScriptedModel([ModelTurn(text="네", input_tokens=10, output_tokens=5)]),
            _usage(s),
            UserSettingsRepository(s),
            UserRepository(s),
        )
        _, answer_id = await asyncio.wait_for(
            uc.execute(_USER, conv.id, _Sink(), expect_message_id=msg.id), timeout=10
        )
    assert post_task is not None
    second_id = await asyncio.wait_for(post_task, timeout=10)

    async with factory() as s:
        messages = await ConversationRepository(s).list_messages(conv.id)
    answer = next(m for m in messages if m.id == answer_id)
    assert answer.context == {"replyTo": msg.id}
    assert any(m.id == second_id for m in messages)
