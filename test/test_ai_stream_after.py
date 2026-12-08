"""AI 대화 SSE(`GET .../stream?after=`) — 이전 차례의 답으로 닫히지 않는다.

POST 의 202 는 요청 커밋 전에 나간다. 그 사이 연 스트림은 아직 새 사용자 메시지를 못 보고
마지막 메시지(이전 차례의 답)를 보고 바로 `done` 으로 닫혔다. `after`(보낸 메시지 id)를 주면
그 메시지 뒤의 답만 끝으로 본다. 없으면 예전 동작 그대로.
"""

import json
from datetime import UTC, datetime

from app.ai.domain.models.conversation import ChatMessage
from app.ai.presentation import router as ai_router
from app.shared.domain.context.user_context import UserContext

_NOW = datetime.now(UTC)


def _m(mid: str, role: str, **kw) -> ChatMessage:
    return ChatMessage(
        id=mid, conversation_id="conv_1", role=role, content="x", created_at=_NOW, **kw
    )


_OLD = [_m("msg_u1", "user"), _m("msg_a1", "assistant")]
_NEW = [*_OLD, _m("msg_u2", "user"), _m("msg_a2", "assistant")]


def test_finished_answer_waits_for_answer_after_the_posted_message():
    # 커밋 전 — 보낸 메시지가 아직 안 보이면 이전 답으로 끝내지 않는다
    assert ai_router._finished_answer(_OLD, "msg_u2") is None
    # 보이지만 답이 아직 없다
    assert ai_router._finished_answer(_NEW[:3], "msg_u2") is None
    assert ai_router._finished_answer(_NEW, "msg_u2").id == "msg_a2"
    # after 없이는 예전대로 마지막 답
    assert ai_router._finished_answer(_OLD, None).id == "msg_a1"
    assert ai_router._finished_answer(_NEW[:3], None) is None


class _PubSub:
    def __init__(self, events: list[dict]) -> None:
        self._events = events

    async def subscribe(self, channel):
        pass

    async def unsubscribe(self, channel):
        pass

    async def listen(self):
        yield {"type": "subscribe", "data": 1}
        for e in self._events:
            yield {"type": "message", "data": json.dumps(e)}


class _Redis:
    def __init__(self, events: list[dict]) -> None:
        self._pubsub = _PubSub(events)

    def pubsub(self):
        return self._pubsub

    async def aclose(self):
        pass


class _Conversations:
    """소유 확인·첫 상태 확인 때는 커밋 전(새 메시지 없음), 그 뒤엔 차례가 끝난 상태."""

    def __init__(self) -> None:
        self.calls = 0

    async def messages(self, user_id, conversation_id):
        self.calls += 1
        return _OLD if self.calls <= 2 else _NEW


async def _stream(monkeypatch, events: list[dict], after: str | None) -> list[dict]:
    monkeypatch.setattr(ai_router.Redis, "from_url", lambda *a, **kw: _Redis(events))
    resp = await ai_router.stream_conversation(
        "conv_1",
        use_case=_Conversations(),  # type: ignore[arg-type]
        current_user=UserContext(id="usr_1", email="a@example.invalid"),
        after=after,
    )
    return [json.loads(item["data"]) async for item in resp.body_iterator]


async def test_stream_opened_before_commit_ignores_previous_turn(monkeypatch):
    events = [
        {"type": "done", "messageId": "msg_a1", "proposalIds": []},  # 이전 차례의 늦은 done
        {"type": "step", "text": "확인하고 있어요"},
        {"type": "done", "messageId": "msg_a2", "proposalIds": []},
    ]
    got = await _stream(monkeypatch, events, after="msg_u2")
    assert got == events[1:]


async def test_stream_without_after_keeps_old_behavior(monkeypatch):
    got = await _stream(monkeypatch, [], after=None)
    assert got == [{"type": "done", "messageId": "msg_a1"}]


# ── 차례가 겹칠 때 — 답에 남은 replyTo 로 자기 차례를 가린다 ──────────────────────
# 차례 1(msg_u1)이 진행 중일 때 msg_u2 를 보내면 저장 순서가 u1, u2, a1 이 된다. a1 은 u2 를
# 보지 못하고 만든 답이므로 after=msg_u2 스트림을 닫으면 안 된다.
_OVERLAP = [
    _m("msg_u1", "user"),
    _m("msg_u2", "user"),
    _m("msg_a1", "assistant", context={"replyTo": "msg_u1"}),
]


def test_finished_answer_skips_answer_of_an_overlapping_turn():
    assert ai_router._finished_answer(_OVERLAP, "msg_u2") is None
    assert ai_router._finished_answer(_OVERLAP, "msg_u1").id == "msg_a1"
    done = [*_OVERLAP, _m("msg_a2", "assistant", context={"replyTo": "msg_u2"})]
    assert ai_router._finished_answer(done, "msg_u2").id == "msg_a2"
    failed = [*_OVERLAP, _m("msg_e2", "assistant", context={"error": "X", "replyTo": "msg_u2"})]
    assert ai_router._finished_answer(failed, "msg_u2").id == "msg_e2"


async def test_stream_ignores_terminal_events_of_other_turns(monkeypatch):
    events = [
        {"type": "delta", "text": "이전 차례 답", "replyTo": "msg_u1"},
        {"type": "proposal", "proposal": {"id": "prop_1"}, "replyTo": "msg_u1"},
        {"type": "done", "messageId": "msg_a1", "proposalIds": [], "replyTo": "msg_u1"},
        {"type": "error", "code": "AI_LLM_UNAVAILABLE", "replyTo": "msg_u1"},
        {"type": "step", "text": "확인하고 있어요", "replyTo": "msg_u2"},
        {"type": "done", "messageId": "msg_a2", "proposalIds": [], "replyTo": "msg_u2"},
    ]
    got = await _stream(monkeypatch, events, after="msg_u2")
    assert got == events[4:]


async def test_redis_sink_tags_every_event_with_reply_to():
    from app.ai.infrastructure.events import RedisEventSink

    published: list[dict] = []

    class _R:
        async def publish(self, channel, data):
            published.append(json.loads(data))

    sink = RedisEventSink(_R(), "conv_1", reply_to="msg_u2")  # type: ignore[arg-type]
    await sink.emit({"type": "step", "text": "x"})
    await sink.emit({"type": "done", "messageId": "msg_a2", "replyTo": "msg_u2"})
    assert [e["replyTo"] for e in published] == ["msg_u2", "msg_u2"]
