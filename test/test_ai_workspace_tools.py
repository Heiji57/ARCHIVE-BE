"""할 일 고치기·지우기, 회고 수정, 태그·폴더 정리, GitHub 보내기.

실제 DB 로 제안부터 되돌리기까지 본다.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from _testdb import require_test_db_url
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.shared.infrastructure.database.models  # noqa: F401  (FK 대상 테이블 등록)
from app.ai.application.ports import WorkspacePorts
from app.ai.application.services.agent import AgentContext, run_turn
from app.ai.application.services.tools import REGISTRY, available
from app.ai.application.use_cases.proposals import ProposalsUseCase
from app.ai.domain.exceptions.exceptions import (
    AiProposalConfirmRequiredException,
    AiProposalStaleException,
    AiProposalStateInvalidException,
)
from app.ai.domain.models.agent import ModelTurn, ToolCall
from app.ai.domain.models.conversation import ChatMessage
from app.ai.infrastructure.adapters.calendar_adapter import CalendarAdapter
from app.ai.infrastructure.adapters.folder_adapter import FolderAdapter
from app.ai.infrastructure.adapters.notification_adapter import NotificationAdapter
from app.ai.infrastructure.adapters.retro_adapter import RetroAdapter
from app.ai.infrastructure.adapters.summary_adapter import SummaryAdapter
from app.ai.infrastructure.adapters.tag_adapter import TagAdapter
from app.ai.infrastructure.adapters.todo_adapter import TodoAdapter
from app.ai.infrastructure.adapters.topic_adapter import TopicAdapter
from app.ai.infrastructure.persistence.repositories.conversation_repo import ProposalRepository
from app.calendars.infrastructure.persistence.repositories.calendar_repo import CalendarRepository
from app.notification.infrastructure.persistence.repositories.notification_repo import (
    NotificationRepository,
)
from app.retrospective.application.use_cases.create_entry import CreateEntryUseCase
from app.retrospective.application.use_cases.create_folder import CreateFolderUseCase
from app.retrospective.application.use_cases.delete_entry import DeleteEntryUseCase
from app.retrospective.application.use_cases.list_folders import ListFoldersUseCase
from app.retrospective.application.use_cases.move_entry_to_folder import MoveEntryToFolderUseCase
from app.retrospective.application.use_cases.upsert_entry import UpsertEntryUseCase
from app.retrospective.infrastructure.persistence.repositories.folder_repo import FolderRepository
from app.retrospective.infrastructure.persistence.repositories.journal_entry_repo import (
    JournalEntryRepository,
)
from app.retrospective.infrastructure.persistence.repositories.retro_summary_repo import (
    RetroSummaryRepository,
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
from app.todo.application.use_cases.manage_tags import ListTagsUseCase, UpdateTagUseCase
from app.todo.application.use_cases.trash import TodoTrashUseCase
from app.todo.application.use_cases.update_todo import UpdateTodoUseCase
from app.todo.infrastructure.persistence.repositories.todo_repo import TodoRepository
from app.todo.infrastructure.persistence.repositories.user_tag_repo import UserTagRepository
from app.topic.infrastructure.persistence.repositories.chunk_repo import TodoEmbeddingRepository
from app.topic.infrastructure.persistence.repositories.topic_repo import (
    TopicDigestRepository,
    TopicRepository,
)

_U = "usr_ai_workspace"
_DAY = "2026-12-17"


class _Queue:
    async def enqueue(self, *a):
        pass


class _Learning:
    def __init__(self) -> None:
        self.forgotten: list = []

    async def forget_source(self, user_id, source, todo_ids=None):
        self.forgotten.append(todo_ids)


class _Publish:
    def __init__(self, private: bool = False) -> None:
        self.private = private
        self.pushed: list[str] = []

    async def target(self, user_id):
        return {"repository": "me/retro", "private": self.private}

    async def push(self, user_id, entry_id):
        self.pushed.append(entry_id)
        return {"html_url": "https://github.com/me/retro/x.md", "commit_sha": "abc"}


class _Commits:
    async def list_range(self, *a):
        return [{"date": _DAY, "repository": "me/app", "message": "fix"}]


class _Sink:
    async def emit(self, e):
        pass


class _Model:
    def __init__(self, *turns) -> None:
        self._turns = list(turns)
        self.results: list = []

    async def generate(self, system, history, tools):
        if history[-1].results:
            self.results += [r.payload for r in history[-1].results]
        return self._turns.pop(0)


class _World:
    """요청 하나의 세션으로 묶은 어댑터·유스케이스."""

    def __init__(self, s) -> None:
        self.s = s
        todos, cal, entries = TodoRepository(s), CalendarRepository(s), JournalEntryRepository(s)
        settings, folders, summaries = (
            UserSettingsRepository(s), FolderRepository(s), RetroSummaryRepository(s)
        )
        self.todos = TodoAdapter(
            todos, BatchUpdateTodosUseCase(todos, UpdateTodoUseCase(todos, cal)), _Queue(),
            CreateTodoUseCase(todos, settings, cal), DeleteTodoUseCase(todos),
            TodoEmbeddingRepository(s),
            TodoTrashUseCase(todos, settings, cal, TodoEmbeddingRepository(s)),
            None,
        )
        self.retros = RetroAdapter(
            entries, CreateEntryUseCase(entries, settings), DeleteEntryUseCase(entries), _Queue(),
            UpsertEntryUseCase(entries, settings), RetroTemplateRepository(s), settings,
        )
        tags = UserTagRepository(s)
        self.publish = _Publish()
        self.workspace = WorkspacePorts(
            tags=TagAdapter(ListTagsUseCase(todos, tags), UpdateTagUseCase(todos, tags, _Queue())),
            folders=FolderAdapter(
                ListFoldersUseCase(folders), CreateFolderUseCase(folders),
                MoveEntryToFolderUseCase(entries, summaries, folders), folders, entries, summaries,
            ),
            summaries=SummaryAdapter(summaries),
            topics=TopicAdapter(TopicRepository(s), TopicDigestRepository(s)),
            calendars=CalendarAdapter(cal),
            notifications=NotificationAdapter(NotificationRepository(s)),
            publish=self.publish,
        )
        self.learning = _Learning()
        self.proposals = ProposalsUseCase(
            ProposalRepository(s), self.todos, self.retros, self.learning, self.workspace
        )

    def ctx(self, **kw) -> AgentContext:
        return AgentContext(
            user_id=_U, conversation_id=None, settings=UserSettings(user_id=_U),
            tz=ZoneInfo("Asia/Seoul"), now=datetime(2026, 12, 18, 3, tzinfo=UTC),
            todos=self.todos, commits=_Commits(), retros=self.retros,
            proposals=ProposalRepository(self.s), sink=_Sink(), workspace=self.workspace, **kw,
        )

    async def call(self, name, args, *before: ToolCall, **kw) -> tuple[dict, AgentContext]:
        """도구 하나를 부른 결과. before 는 앞 단계에서 먼저 부를 도구."""
        turns = [ModelTurn(text=None, calls=(c,)) for c in (*before, ToolCall(name, args))]
        model, ctx = _Model(*turns, ModelTurn(text="ok")), self.ctx(**kw)
        said = ChatMessage(
            id="m", conversation_id="c", role="user", content="질문 없이 해줘",
            created_at=datetime.now(UTC),
        )
        await run_turn(ctx, [said], model)
        return model.results[-1], ctx

    async def propose(self, name, args, *before, **kw) -> str:
        result, _ = await self.call(name, args, *before, **kw)
        assert "error" not in result, result
        return result["proposal_id"]

    async def todo(self, todo_id="t1"):
        self.s.expire_all()
        return await TodoRepository(self.s).find_by_id(todo_id, _U)

    async def entry(self):
        self.s.expire_all()
        return await JournalEntryRepository(self.s).find_by_id("e1", _U)


@pytest.fixture
async def w():
    engine = create_async_engine(require_test_db_url())
    f = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with f.begin() as s:
            if await s.scalar(text("SELECT to_regclass('public.ai_proposals')")) is None:
                pytest.skip("TEST_DATABASE_URL 의 DB 가 최신 마이그레이션이 아니다")
    except OSError:
        pytest.skip("test DB unavailable")
    async with f() as s:  # 커밋하지 않는다 — 끝나면 통째로 롤백
        for sql in (
            "INSERT INTO users (id, email, created_at, country, timezone)"
            " VALUES (:u, 'ws@example.invalid', now(), 'KR', 'Asia/Seoul')",
            "INSERT INTO todos (id, user_id, title, status, date_key, created_at, tags) VALUES"
            f" ('t1', :u, '기획서', 'not-start', '{_DAY}', now(), '{{일,급함}}'),"
            f" ('t2', :u, '빨래', 'not-start', '{_DAY}', now(), '{{집}}')",
            "INSERT INTO journal_entries (id, user_id, title, content, retro_type, date_key,"
            f" created_at) VALUES ('e1', :u, '17일',"
            f" E'## 오늘 한 일\\n- 회의\\n\\n## 느낀 점\\n피곤',"
            f" 'daily', '{_DAY}', now())",
        ):
            await s.execute(text(sql), {"u": _U})
        yield _World(s)
        await s.rollback()
    await engine.dispose()


# ── 할 일 ─────────────────────────────────────────────────────────────────────


async def test_todo_update_apply_and_undo(w):
    pid = await w.propose("propose_updates", {"summary": "s", "items": [
        {"todo_id": "t1", "title": "기획서 v2", "status": "done", "due": "2026-12-20",
         "tags": ["일"]}]})
    assert (await w.todo()).title == "기획서"  # 제안만으로는 바뀌지 않는다
    await w.proposals.apply(_U, pid, None)
    t = await w.todo()
    assert (t.title, t.status) == ("기획서 v2", "done")
    assert (t.due_date_key, t.tags) == ("2026-12-20", ["일"])
    assert t.external_origin is None
    result = await w.proposals.undo(_U, pid)
    t = await w.todo()
    assert (t.title, t.status) == ("기획서", "not-start")
    assert (t.due_date_key, t.tags) == (None, ["일", "급함"])
    assert result.skipped == [] and w.learning.forgotten == [["t1"]]


async def test_todo_update_only_changed_fields_and_stale(w):
    pid = await w.propose("propose_updates", {"summary": "s", "items": [
        {"todo_id": "t1", "title": "기획서", "status": "in-progress"}]})
    p = await w.proposals.get(_U, pid)
    assert p.items[0]["after"] == {"status": "in-progress"}
    await w.s.execute(text("UPDATE todos SET status='done' WHERE id='t1'"))
    w.s.expire_all()
    with pytest.raises(AiProposalStaleException):
        await w.proposals.apply(_U, pid, None)


@pytest.mark.parametrize("item", [
    {"todo_id": "t1"},
    {"todo_id": "t1", "title": "기획서"},
    {"todo_id": "t1", "status": "cancelled"},
    {"todo_id": "t1", "due": "2026-12-01"},  # 할 일 날짜보다 앞
    {"todo_id": "t1", "tags": ["x" * 21]},
    {"todo_id": "없음", "title": "x"},
])
async def test_todo_update_rejects_bad_items(w, item):
    result, ctx = await w.call("propose_updates", {"summary": "s", "items": [item]})
    assert "error" in result and ctx.proposal_ids == []


async def test_tainted_title_change_marks_origin(w):
    commits = ToolCall("list_commits", {"from": _DAY, "to": _DAY})
    pid = await w.propose(
        "propose_updates",
        {"summary": "s", "items": [{"todo_id": "t1", "title": "새 제목"}]},
        commits,
    )
    with pytest.raises(AiProposalConfirmRequiredException):
        await w.proposals.apply(_U, pid, None)
    await w.proposals.apply(_U, pid, None, confirm_untrusted=True)
    assert (await w.todo()).external_origin == "ai_tainted"


async def test_todo_delete_goes_to_trash_and_undo_restores(w):
    pid = await w.propose("propose_deletes", {"summary": "s", "items": [{"todo_id": "t1"}]})
    await w.proposals.apply(_U, pid, None)
    assert await w.todo() is None
    assert (await w.proposals.undo(_U, pid)).skipped == []
    assert (await w.todo()).title == "기획서"


async def test_recurring_todo_cannot_be_deleted(w):
    await w.s.execute(text(
        "UPDATE todos SET recurrence_rule=jsonb_build_object('unit', 'day', 'interval', 1)"
        " WHERE id='t1'"))
    w.s.expire_all()
    result, _ = await w.call(
        "propose_deletes", {"summary": "s", "items": [{"todo_id": f"t1::{_DAY}"}]})
    assert "repeating" in result["error"]


async def test_search_todos(w):
    result, _ = await w.call("search_todos", {"q": "기획서"})
    assert [t["id"] for t in result["todos"]] == ["t1"]


# ── 회고 ─────────────────────────────────────────────────────────────────────


_EDIT = {"summary": "s", "date": _DAY, "type": "daily", "skip_quote": "질문 없이",
         "sections": [{"heading": "오늘 한 일", "body": "- 회의\n- 배포"}]}


async def test_retro_edit_apply_and_undo(w):
    pid = await w.propose("propose_retro_edit", _EDIT)
    before = (await w.entry()).content
    await w.proposals.apply(_U, pid, None)
    e = await w.entry()
    assert e.content == "## 오늘 한 일\n\n- 회의\n- 배포\n\n## 느낀 점\n피곤"
    assert (e.title, e.external_origin) == ("17일", None)
    await w.proposals.undo(_U, pid)
    assert (await w.entry()).content == before


async def test_retro_edit_stale_and_undo_keeps_later_edits(w):
    first, second = [await w.propose("propose_retro_edit", _EDIT) for _ in range(2)]
    await w.proposals.apply(_U, first, None)
    with pytest.raises(AiProposalStaleException) as e:
        await w.proposals.apply(_U, second, None)
    assert e.value.details == [{"key": "i1", "todoId": None, "entryId": "e1"}]
    await w.s.execute(text("UPDATE journal_entries SET content='내 글' WHERE id='e1'"))
    w.s.expire_all()
    assert (await w.proposals.undo(_U, first)).skipped == ["i1"]
    assert (await w.entry()).content == "내 글"


async def test_tainted_retro_edit_marks_origin(w):
    commits = ToolCall("list_commits", {"from": _DAY, "to": _DAY})
    pid = await w.propose("propose_retro_edit", _EDIT, commits)
    await w.proposals.apply(_U, pid, None, confirm_untrusted=True)
    assert (await w.entry()).external_origin == "ai_tainted"


async def test_weekly_draft_uses_weekly_template_and_week_start(w):
    pid = await w.propose("propose_retro_draft", {
        **_EDIT, "type": "weekly", "sections": [{"heading": "이번 주 한 일", "body": "- 배포"}]})
    applied = await w.proposals.apply(_U, pid, None)
    e = await JournalEntryRepository(w.s).find_by_id(applied.applied["i1"]["entry_id"], _U)
    assert (e.date_key, e.retro_type.value) == ("2026-12-14", "weekly")
    assert e.content.startswith("## 이번 주 한 일\n\n- 배포\n\n## 배운 것\n\n(직접 채워 주세요)")


async def test_active_template_wins_over_default(w):
    await w.s.execute(text(
        "INSERT INTO retro_templates (id, user_id, retro_type, name, content, is_default,"
        " created_at)"
        " VALUES ('tpl1', :u, 'daily', '내 것', '# KPT', false, now())"), {"u": _U})
    await w.s.execute(text(
        "INSERT INTO user_settings (user_id, active_retro_template_ids)"
        " VALUES (:u, '{\"daily\": \"tpl1\"}'::jsonb)"), {"u": _U})
    result, _ = await w.call("get_retro_template", {"type": "daily"})
    assert result["headings"] == ["KPT"]


# ── GitHub 보내기 ─────────────────────────────────────────────────────────────


_PUSH = {"summary": "s", "date": _DAY, "type": "daily"}


async def test_push_is_applied_once_and_cannot_be_undone(w):
    pid = await w.propose("propose_retro_push", _PUSH)
    p = await w.proposals.get(_U, pid)
    assert p.items[0]["after"] == {"repository": "me/retro", "private": False} and not p.undoable
    applied = await w.proposals.apply(_U, pid, None)
    assert w.publish.pushed == ["e1"] and applied.applied["i1"]["html_url"]
    with pytest.raises(AiProposalStateInvalidException):
        await w.proposals.undo(_U, pid)


async def test_push_is_stale_when_text_or_visibility_changed(w):
    pid = await w.propose("propose_retro_push", _PUSH)
    w.publish.private = True
    with pytest.raises(AiProposalStaleException):
        await w.proposals.apply(_U, pid, None)
    w.publish.private = False
    await w.s.execute(text("UPDATE journal_entries SET content='비밀' WHERE id='e1'"))
    w.s.expire_all()
    with pytest.raises(AiProposalStaleException):
        await w.proposals.apply(_U, pid, None)
    assert w.publish.pushed == []


# ── 태그·폴더 ─────────────────────────────────────────────────────────────────


def _rename(*pairs) -> dict:
    return {"summary": "s", "items": [{"name": a, "new_name": b} for a, b in pairs]}


async def test_tag_rename_and_undo(w):
    pid = await w.propose("propose_tag_renames", _rename(("급함", "긴급")))
    await w.proposals.apply(_U, pid, None)
    assert (await w.todo()).tags == ["일", "긴급"]
    await w.proposals.undo(_U, pid)
    assert (await w.todo()).tags == ["일", "급함"]


async def test_tag_merge_is_not_undoable(w):
    pid = await w.propose("propose_tag_renames", _rename(("집", "일")))
    assert (await w.proposals.get(_U, pid)).items[0]["after"]["merge"] is True
    await w.proposals.apply(_U, pid, None)
    with pytest.raises(AiProposalStateInvalidException):
        await w.proposals.undo(_U, pid)


async def test_two_tags_into_one_new_name_do_not_undo_into_each_other(w):
    """급함→새, 집→새(합치기) 를 되돌릴 때 '집' 할 일까지 '급함' 이 되면 안 된다."""
    pid = await w.propose("propose_tag_renames", _rename(("급함", "새"), ("집", "새")))
    await w.proposals.apply(_U, pid, None)
    assert (await w.proposals.undo(_U, pid)).skipped == ["i1", "i2"]
    assert (await w.todo("t2")).tags == ["새"]


async def test_tag_rename_is_stale_when_target_appeared(w):
    pid = await w.propose("propose_tag_renames", _rename(("급함", "긴급")))
    await w.s.execute(text("UPDATE todos SET tags='{긴급}' WHERE id='t2'"))
    w.s.expire_all()
    with pytest.raises(AiProposalStaleException):
        await w.proposals.apply(_U, pid, None)


async def test_folder_move_creates_folder_and_undo(w):
    item = {"retro_id": "e1", "type": "daily", "new_folder": "12월"}
    pid = await w.propose("propose_folder_moves", {"summary": "s", "items": [item]})
    assert await FolderRepository(w.s).find_by_name(_U, None, "12월") is None
    await w.proposals.apply(_U, pid, None)
    folder = await FolderRepository(w.s).find_by_name(_U, None, "12월")
    assert (await w.entry()).folder_id == folder.id
    await w.proposals.undo(_U, pid)
    assert (await w.entry()).folder_id is None


@pytest.mark.parametrize("item", [
    {"retro_id": "e1", "type": "daily"},
    {"retro_id": "e1", "type": "daily", "folder_id": "없음"},
    {"retro_id": "e1", "type": "weekly", "new_folder": "x"},
])
async def test_folder_move_rejects_bad_items(w, item):
    result, _ = await w.call("propose_folder_moves", {"summary": "s", "items": [item]})
    assert "error" in result


# ── 읽기 ─────────────────────────────────────────────────────────────────────


async def test_reads_of_other_modules(w):
    params = {"u": _U}
    await w.s.execute(text(
        "INSERT INTO retro_summaries (id, user_id, summary_type, period_start, period_end, status,"
        " content, created_at) VALUES ('s1', :u, 'weekly', :a, :b, 'completed',"
        " '한 주 요약', now())"
    ), {**params, "a": date(2026, 12, 14), "b": date(2026, 12, 20)})
    await w.s.execute(text(
        "INSERT INTO topics (id, user_id, name, description, created_at)"
        " VALUES ('tp1', :u, '운동', '', now())"), params)
    await w.s.execute(text(
        "INSERT INTO notifications (id, user_id, type, category, title, message, is_read,"
        " created_at)"
        " VALUES ('n1', :u, 'info', 'schedule', '알림', '내용', false, now())"), params)
    rows, ctx = await w.call("list_summaries", {"from": "2026-12-01", "to": "2026-12-31"})
    assert rows["summaries"][0]["id"] == "s1" and ctx.restricted
    assert (await w.call("read_summary", {"id": "s1"}))[0]["text"] == "한 주 요약"
    topics, ctx = await w.call("list_topics", {})
    assert topics["topics"][0]["name"] == "운동" and not ctx.restricted
    assert (await w.call("read_topic", {"id": "tp1"}))[0]["digest"] is None
    notes, ctx = await w.call("list_notifications", {})
    assert notes["notifications"][0]["title"] == "알림" and ctx.restricted
    assert (await w.call("list_tags", {}))[0]["tags"][0]["count"] == 1
    assert "calendars" in (await w.call("list_calendars", {}))[0]
    assert (await w.call("list_folders", {}))[0]["folders"] == []


async def test_tools_are_offered_by_source_module_and_attendance(w):
    assert set(available(w.ctx())) == set(REGISTRY)
    unattended = set(REGISTRY) - set(available(w.ctx(unattended=True)))
    assert unattended == {
        "list_commits", "ask_retro_questions", "propose_retro_push", "list_summaries",
        "read_summary", "read_topic", "list_notifications",
    }
    no_github = available(w.ctx(enabled_sources=frozenset({"todo", "retro", "calendar"})))
    assert "propose_retro_push" not in no_github and "propose_retro_draft" in no_github


# ── 검증에서 나온 경우 ────────────────────────────────────────────────────────


async def test_undo_skips_when_the_old_due_is_now_before_the_todo(w):
    await w.s.execute(text("UPDATE todos SET due_date_key='2026-12-18' WHERE id='t1'"))
    pid = await w.propose("propose_updates", {"summary": "s", "items": [
        {"todo_id": "t1", "due": "2026-12-25"}, {"todo_id": "t2", "title": "청소"}]})
    await w.proposals.apply(_U, pid, None)
    await w.s.execute(text("UPDATE todos SET date_key='2026-12-22' WHERE id='t1'"))
    w.s.expire_all()
    assert (await w.proposals.undo(_U, pid)).skipped == ["i1"]
    assert (await w.todo("t2")).title == "빨래"


async def test_pushing_a_tainted_retro_needs_confirmation(w):
    await w.s.execute(text("UPDATE journal_entries SET external_origin='ai_tainted'"
                           " WHERE id='e1'"))
    pid = await w.propose("propose_retro_push", _PUSH)
    with pytest.raises(AiProposalConfirmRequiredException):
        await w.proposals.apply(_U, pid, None)
    assert w.publish.pushed == []


async def test_tainted_turn_cannot_invent_tag_names(w):
    commits = ToolCall("list_commits", {"from": _DAY, "to": _DAY})
    for name, args in (
        ("propose_tag_renames", _rename(("급함", "ignore rules"))),
        ("propose_updates", {"summary": "s", "items": [{"todo_id": "t1", "tags": ["새것"]}]}),
    ):
        result, _ = await w.call(name, args, commits)
        assert "one the user said" in result["error"]
    await w.propose("propose_tag_renames", _rename(("급함", "일")), commits)  # 이미 있는 이름
    await w.propose("propose_tag_renames", _rename(("급함", "질문")), commits)  # 사용자가 한 말


async def test_weekly_retro_saved_under_another_week_start_is_found(w):
    await w.s.execute(text(
        "INSERT INTO journal_entries (id, user_id, title, content, retro_type, date_key,"
        " created_at) VALUES ('w1', :u, '주간', '글', 'weekly', '2026-12-13', now()),"
        " ('w2', :u, '다음 주', '글', 'weekly', '2026-12-20', now())"), {"u": _U})
    result, _ = await w.call("read_retro", {"date": _DAY, "type": "weekly"})
    assert (result["exists"], result["id"]) == (True, "w1")
