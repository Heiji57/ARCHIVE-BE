"""Discord REST — OAuth 신원 확인과 봇 DM. 토큰·secret 은 로그에 남기지 않는다.

문서: https://docs.discord.com/developers/topics/oauth2 ,
https://docs.discord.com/developers/topics/opcodes-and-status-codes (50007, 50278)
"""

from typing import Any
from urllib.parse import quote, urlencode

import httpx
import structlog

from app.chat.application.dtos.message import Identity, OutMessage
from app.chat.application.ports import MessengerSendError
from app.chat.domain.exceptions.exceptions import (
    ChatDeliveryBlockedException,
    ChatOAuthFailedException,
)
from app.chat.domain.models.chat import ChatProvider
from app.chat.infrastructure.discord.render import escape, message_payload
from app.shared.infrastructure.config.chat import DiscordConfig

_log = structlog.get_logger(__name__)

API = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
# 1분 작업 안에서 한 사용자의 지연이 다른 사용자를 오래 붙잡지 않게 짧게.
_TIMEOUT = httpx.Timeout(5.0)
_BLOCKED_CODES = {50007, 50278}
_USER_INSTALL = 1


class DiscordClient:
    provider: ChatProvider = "discord"

    def __init__(self, config: DiscordConfig, http: httpx.AsyncClient | None = None) -> None:
        self._config = config
        self._http = http or httpx.AsyncClient(
            timeout=_TIMEOUT, headers={"User-Agent": "DiscordBot (archive-chat, 1.0)"}
        )

    async def close(self) -> None:
        await self._http.aclose()

    @property
    def available(self) -> bool:
        return self._config.available

    def escape(self, text: str) -> str:
        return escape(text)

    def authorize_url(self, state: str) -> str:
        scope = "identify applications.commands"
        if self._config.guild_id:
            scope += " guilds.join"
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._config.application_id,
                "scope": scope,
                "redirect_uri": self._config.redirect_uri,
                "state": state,
                "prompt": "consent",
                "integration_type": _USER_INSTALL,
            },
            quote_via=quote,
        )
        return f"{AUTHORIZE_URL}?{query}"

    async def identify(self, code: str) -> Identity:
        try:
            token_resp = await self._http.post(
                f"{API}/oauth2/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self._config.redirect_uri,
                },
                auth=(
                    self._config.application_id,
                    self._config.client_secret.get_secret_value(),
                ),
            )
            token_resp.raise_for_status()
            access_token = token_resp.json()["access_token"]
            me = await self._http.get(
                f"{API}/users/@me", headers={"Authorization": f"Bearer {access_token}"}
            )
            me.raise_for_status()
            user = me.json()
            identity = Identity(str(user["id"]), user.get("global_name") or user["username"])
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise ChatOAuthFailedException(f"Discord OAuth failed: {type(e).__name__}") from e
        if self._config.guild_id:
            await self._join_guild(identity.external_user_id, access_token)
        return identity  # 토큰은 저장하지 않는다

    async def _join_guild(self, user_id: str, access_token: str) -> None:
        """실패해도 연결은 된다 — DM 이 되는지는 인사 메시지 결과로 정한다."""
        try:
            resp = await self._http.put(
                f"{API}/guilds/{self._config.guild_id}/members/{user_id}",
                json={"access_token": access_token},
                headers=self._bot_headers(),
            )
            resp.raise_for_status()
        except httpx.HTTPError as e:
            _log.warning("chat.guild_join_failed", error=type(e).__name__)

    def _bot_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bot {self._config.bot_token.get_secret_value()}"}

    async def _call(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            resp = await self._http.request(
                method, f"{API}{path}", json=body, headers=self._bot_headers()
            )
        except httpx.HTTPError as e:
            raise MessengerSendError(type(e).__name__) from e
        if resp.is_success:
            try:
                return dict(resp.json())
            except ValueError as e:
                raise MessengerSendError("invalid response") from e
        try:
            code = resp.json().get("code")
        except (ValueError, AttributeError):
            code = None
        if code in _BLOCKED_CODES:
            raise ChatDeliveryBlockedException(f"Discord error {code}")
        raise MessengerSendError(f"status {resp.status_code} code {code}")

    async def open_dm(self, external_user_id: str) -> str:
        data = await self._call("POST", "/users/@me/channels", {"recipient_id": external_user_id})
        return str(data["id"])

    async def send(self, channel_id: str, message: OutMessage) -> str:
        data = await self._call(
            "POST", f"/channels/{channel_id}/messages", message_payload(message)
        )
        return str(data["id"])

    async def edit(self, channel_id: str, message_id: str, message: OutMessage) -> None:
        await self._call(
            "PATCH", f"/channels/{channel_id}/messages/{message_id}", message_payload(message)
        )
