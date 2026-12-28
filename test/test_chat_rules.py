"""메신저 연동의 순수 규칙 — 서명, 시각 계산, 버튼 한 번 적용 판정, Discord 모양, 도구 범위."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.ai.application.services.agent_context import AgentContext
from app.ai.application.services.tools import available
from app.chat.application import render
from app.chat.application.dtos.message import Button, Modal, ModalField, OutMessage, Reply
from app.chat.application.ports import MessengerSendError
from app.chat.application.use_cases.interactions import parse_day
from app.chat.application.use_cases.retro import RETRO_TOOLS
from app.chat.domain.exceptions.exceptions import ChatDeliveryBlockedException
from app.chat.domain.services import timing
from app.chat.domain.services.approval import one_click
from app.chat.infrastructure.discord.client import DiscordClient
from app.chat.infrastructure.discord.render import (
    escape,
    message_payload,
    parse_interaction,
    response_payload,
)
from app.chat.infrastructure.discord.signature import verify
from app.settings.domain.models.preferences import QuietHours
from app.settings.domain.models.user_settings import UserSettings
from app.shared.infrastructure.config.chat import DiscordConfig

_TZ = ZoneInfo("Asia/Seoul")


def _at(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2027, 3, day, hour, minute, tzinfo=_TZ)


def test_signature_accepts_only_fresh_and_untouched_requests():
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    body, ts, now = b'{"type":1}', "1000", 1000.0
    signature = key.sign(ts.encode() + body).hex()
    assert verify(public, signature, ts, body, now)
    assert not verify(public, signature, ts, body + b" ", now)  # 본문이 바뀜
    assert not verify(public, signature, ts, body, now + 301)  # 오래된 timestamp
    assert not verify(public, "00" * 64, ts, body, now)
    assert not verify(public, "zz", ts, body, now)
    assert not verify(public, signature, "abc", body, now)
    assert not verify("", signature, ts, body, now)


def test_reminder_window_never_sends_late():
    start = _at(14)
    assert not timing.reminder_due(start, _at(13, 49), 10)
    assert timing.reminder_due(start, _at(13, 50), 10)
    assert not timing.reminder_due(start, start, 10)  # 시작 시각이 지나면 안 보냄
    # 0분 전 = 방금(2분 안) 시작한 것
    assert timing.reminder_due(start, start, 0)
    assert timing.reminder_due(start, start + timedelta(seconds=110), 0)
    assert not timing.reminder_due(start, start + timedelta(minutes=2), 0)
    assert not timing.reminder_due(start, start - timedelta(seconds=30), 0)


def test_gap_is_reported_only_when_it_just_started_and_is_long_enough():
    work = (_at(9), _at(18))
    busy = [(_at(9), _at(10)), (_at(10, 20), _at(12))]
    assert timing.gap_starting(busy, *work, _at(10, 1)) is None  # 20분뿐
    assert timing.gap_starting(busy, *work, _at(12, 2)) == (_at(12), _at(18))
    assert timing.gap_starting(busy, *work, _at(12, 10)) is None  # 이미 지난 시작
    assert timing.gap_starting([], *work, _at(9)) == work


def test_retro_keeps_the_original_date_when_quiet_hours_cross_midnight():
    off = QuietHours()
    assert timing.retro_target(_at(21, 30), "21:30", off, None) == date(2027, 3, 1)
    assert timing.retro_target(_at(21, 29), "21:30", off, None) is None
    assert timing.retro_target(_at(21, 30), "21:30", off, date(2027, 3, 1)) is None  # 하루 한 번
    quiet = QuietHours(enabled=True, start="21:00", end="07:00")
    assert timing.retro_target(_at(21, 30), "21:30", quiet, None) is None
    # 다음 날 아침에 보내지만 대상은 전날
    assert timing.retro_target(_at(7, 1, day=2), "21:30", quiet, None) == date(2027, 3, 1)


def test_one_click_only_for_own_commits():
    assert not one_click(None)
    assert one_click({"tainted": False})
    assert one_click({"tainted": True, "sources": ["github", "ai_commit"], "flagged": 0})
    assert not one_click({"tainted": True, "sources": ["github"], "flagged": 1})
    assert not one_click({"tainted": True, "sources": ["github", "google"], "flagged": 0})
    assert not one_click(
        {"tainted": True, "sources": ["github"], "flagged": 0, "unverified_commits": True}
    )


def test_text_written_by_others_cannot_become_links_or_mentions():
    out = escape("@everyone <@1> [x](https://evil.example) www.evil.example discord.gg/abc")
    assert "://" not in out and "www.evil" not in out and "discord.gg" not in out
    assert "<@1>" not in out and "](" not in out
    payload = message_payload(OutMessage("@everyone", [Button("ok", "done", index=0)], "chatd_1"))
    assert payload["allowed_mentions"] == {"parse": []}
    assert payload["components"][0]["components"][0]["custom_id"] == "chat:done:chatd_1:0"


def test_interaction_shapes():
    component = {
        "id": "i1",
        "type": 3,
        "user": {"id": "42"},
        "data": {"custom_id": "chat:done:chatd_1:0"},
    }
    parsed = parse_interaction(component)
    assert parsed is not None
    assert (parsed.action, parsed.delivery_id, parsed.index, parsed.external_user_id) == (
        "done",
        "chatd_1",
        0,
        "42",
    )
    modal = {
        "id": "i2",
        "type": 5,
        "member": {"user": {"id": "42"}},
        "data": {
            "custom_id": "chat:addm:chatd_1",
            "components": [
                {"type": 18, "component": {"type": 4, "custom_id": "title", "value": "장보기"}}
            ],
        },
    }
    parsed = parse_interaction(modal)
    assert parsed is not None and parsed.fields == {"title": "장보기"}
    assert parse_interaction({"type": 3, "data": {"custom_id": "other:1"}}) is None
    shaped = response_payload(
        Reply(
            "modal",
            modal=Modal("addm", "chatd_1", "직접 추가", [ModalField("t", "할 일", True, 9)]),
        )
    )
    assert shaped["type"] == 9 and shaped["data"]["components"][0]["type"] == 18


def test_direct_add_date_defaults_to_tomorrow():
    today = date(2027, 3, 1)
    for raw in ("", "  ", "내일", "Tomorrow"):
        assert parse_day(raw, today) == date(2027, 3, 2)
    assert parse_day("오늘", today) == today
    assert parse_day("2027-04-05", today) == date(2027, 4, 5)
    assert parse_day("다음 주", today) is None


def _ctx(**kw) -> AgentContext:
    return AgentContext(
        user_id="u",
        conversation_id="c",
        settings=UserSettings.default("u"),
        tz=_TZ,
        now=datetime.now(UTC),
        todos=None,  # type: ignore[arg-type]
        commits=None,  # type: ignore[arg-type]
        retros=None,  # type: ignore[arg-type]
        proposals=None,  # type: ignore[arg-type]
        sink=None,  # type: ignore[arg-type]
        **kw,
    )


def test_retro_turn_allow_list_does_not_change_other_turns():
    """`allowed_tools` 를 주지 않은 대화·예약 차례의 도구는 예전 규칙 그대로."""
    chat = available(_ctx())
    scheduled = available(_ctx(unattended=True))
    assert set(scheduled) == {name for name, tool in chat.items() if tool.unattended}
    assert "list_commits" in chat and "list_commits" not in scheduled

    retro = set(available(_ctx(unattended=True, allowed_tools=RETRO_TOOLS)))
    assert "list_commits" in retro and retro <= RETRO_TOOLS
    assert {"propose_retro_draft", "propose_todos", "propose_moves"} <= retro
    assert not {n for n in retro if n.startswith("propose_")} - {
        "propose_retro_draft",
        "propose_todos",
        "propose_moves",
    }


def test_missing_keys_mean_unavailable():
    assert not DiscordClient(DiscordConfig(_env_file=None), httpx.AsyncClient()).available


def test_authorize_url_asks_guild_join_only_with_a_guild():
    base = {"application_id": "1", "redirect_uri": "http://x/cb"}
    plain = DiscordClient(DiscordConfig(_env_file=None, **base), httpx.AsyncClient())
    url = plain.authorize_url("st")
    assert "integration_type=1" in url and "guilds.join" not in url and "state=st" in url
    joined = DiscordClient(DiscordConfig(_env_file=None, guild_id="9", **base), httpx.AsyncClient())
    assert "guilds.join" in joined.authorize_url("st")


async def test_discord_client_calls_and_blocked_codes():
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "t"})
        if request.url.path.endswith("/users/@me"):
            return httpx.Response(200, json={"id": "7", "username": "n", "global_name": None})
        if request.url.path.endswith("/users/@me/channels"):
            return httpx.Response(403, json={"code": 50007})
        return httpx.Response(429, json={})

    client = DiscordClient(
        DiscordConfig(_env_file=None, application_id="1", client_secret="s", bot_token="b"),
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    identity = await client.identify("code")
    assert (identity.external_user_id, identity.account_name) == ("7", "n")
    with pytest.raises(ChatDeliveryBlockedException):
        await client.open_dm("7")
    with pytest.raises(MessengerSendError):
        await client.send("c", OutMessage("x"))


def test_invite_links_on_the_old_domain_are_broken_too():
    for url in ("discordapp.com/invite/abc", "discord.com/invite/abc", "discord.gg/abc"):
        assert url not in escape(url)


def test_draft_quote_is_readable_and_stays_neutralised():
    content = (
        "## 오늘 한 일\n\n- **배포** [문서](https://x.test)\n- @everyone\n\n"
        "## 배운 점\n\n(직접 채워 주세요)\n\n## 내일\n\n### 오전\n\n회의"
    )
    text, cut_off = render.quote(content, escape)
    assert not cut_off
    assert text.split("\n")[0] == "> **오늘 한 일**"
    assert "> **내일**" in text and "> **오전**" in text
    assert "배운 점" not in text and "직접 채워" not in text and "##" not in text
    assert "> • 배포" in text
    assert "](" not in text and "https://" not in text  # 링크는 그대로 무력화


def test_draft_quote_keeps_code_like_text_as_written():
    content = (
        "- `__init__.py` 와 __slots__, a**b**c, src/**/x/** 수정\n"
        "- **`a**b`** 확인 `@everyone` [x](https://y.test)\n"
        "```\n# 주석 __name__\n- **kwargs**\n```"
    )
    plain = "• __init__.py 와 __slots__, a**b**c, src/**/x/** 수정"
    text, _ = render.quote(content, lambda x: x)
    assert text.split("\n") == [
        f"> {plain}",
        "> • a**b 확인 @everyone [x](https://y.test)",
        "> # 주석 __name__",
        "> - **kwargs**",
    ]
    escaped, _ = render.quote(content, escape)
    assert "\\_\\_init\\_\\_.py" in escaped  # 화면에는 __init__.py
    assert "](" not in escaped and "https://" not in escaped


def test_only_the_fixed_prompt_turn_reads_ai_commit():
    base = dict(
        user_id="u", conversation_id=None, settings=UserSettings.default("u"),
        tz=ZoneInfo("UTC"), now=datetime.now(UTC), todos=None, commits=None, retros=None,
        proposals=None, sink=None, unattended=True,
    )  # fmt: skip
    scheduled = AgentContext(**base)
    retro = AgentContext(**base, allowed_tools=RETRO_TOOLS)
    assert "ai_commit" in scheduled.hidden_origins
    assert retro.hidden_origins == scheduled.hidden_origins - {"ai_commit"}
    assert {"ai_tainted", "google_invite"} <= retro.hidden_origins
