"""메신저(Discord) 연결·설정 API 와 Discord interactions 수신."""

import json
import time
from datetime import UTC, datetime
from typing import Any

import structlog
from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, BackgroundTasks, Depends, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.chat.application.dtos.message import OutMessage
from app.chat.application.ports import (
    ChangePublisher,
    MessengerPort,
    MessengerSendError,
    Transaction,
)
from app.chat.application.use_cases.connections import ChatConnectionsUseCase
from app.chat.application.use_cases.interactions import ChatInteractionUseCase
from app.chat.domain.models.chat import ChatProvider
from app.chat.infrastructure.discord.render import is_ping, parse_interaction, response_payload
from app.chat.infrastructure.discord.signature import verify
from app.chat.presentation.requests.requests import UpdateChatConnectionRequest
from app.chat.presentation.responses.responses import (
    AuthorizeUrlResponse,
    ChatConnectionResponse,
)
from app.shared.domain.context.user_context import UserContext
from app.shared.domain.exceptions.base import BaseAppException
from app.shared.infrastructure.auth.jwt import get_current_user
from app.shared.infrastructure.config.settings import AppConfig
from app.shared.presentation.schemas.response import ApiResponse

_log = structlog.get_logger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"], route_class=DishkaRoute)

MAX_INTERACTION_BYTES = 64 * 1024


@router.get("/connections", response_model=ApiResponse[list[ChatConnectionResponse]])
async def list_connections(
    use_case: FromDishka[ChatConnectionsUseCase],
    current_user: UserContext = Depends(get_current_user),
) -> ApiResponse[list[ChatConnectionResponse]]:
    found = await use_case.list_all(current_user.id)
    return ApiResponse.ok([ChatConnectionResponse.of(p, c, a) for p, c, a in found])


@router.post("/discord/interactions", include_in_schema=False)
async def discord_interactions(
    request: Request,
    background: BackgroundTasks,
    config: FromDishka[AppConfig],
    use_case: FromDishka[ChatInteractionUseCase],
    publisher: FromDishka[ChangePublisher],
    messenger: FromDishka[MessengerPort],
    tx: FromDishka[Transaction],
) -> Response:
    """인증은 서명이다 — 원문 바이트로 검증하기 전에는 본문을 해석하지 않는다."""
    body = await _read_limited(request)
    if (
        body is None
        or not messenger.available
        or not verify(
            config.discord.public_key,
            request.headers.get("X-Signature-Ed25519", ""),
            request.headers.get("X-Signature-Timestamp", ""),
            body,
            time.time(),
        )
    ):
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        data: Any = json.loads(body)
    except ValueError:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    if not isinstance(data, dict):
        return Response(status_code=status.HTTP_400_BAD_REQUEST)
    if is_ping(data):
        return JSONResponse({"type": 1})
    interaction = parse_interaction(data)
    if interaction is None:
        return Response(status_code=status.HTTP_400_BAD_REQUEST)

    outcome = await use_case.handle(interaction, datetime.now(UTC))
    await tx.commit()  # 이벤트는 커밋 뒤에
    if outcome.changed is not None:
        await publisher.changed(outcome.user_id, outcome.changed)
    if outcome.edit_original is not None:
        background.add_task(_edit, messenger, *outcome.edit_original)
    return JSONResponse(response_payload(outcome.reply), background=background)


@router.post("/{provider}/connect/init", response_model=ApiResponse[AuthorizeUrlResponse])
async def connect_init(
    provider: ChatProvider,
    use_case: FromDishka[ChatConnectionsUseCase],
    current_user: UserContext = Depends(get_current_user),
) -> ApiResponse[AuthorizeUrlResponse]:
    url = await use_case.connect_init(current_user.id, provider)
    return ApiResponse.ok(AuthorizeUrlResponse(authorize_url=url))


@router.get("/{provider}/callback", response_class=HTMLResponse)
async def callback(
    provider: ChatProvider,
    use_case: FromDishka[ChatConnectionsUseCase],
    config: FromDishka[AppConfig],
    code: str = "",
    state: str = "",
) -> HTMLResponse:
    origin = config.frontend_url.rstrip("/")
    error = "CHAT_OAUTH_FAILED"
    try:
        if code and state:  # 사용자가 취소하면 code 없이 온다
            await use_case.handle_callback(provider, code, state)
            return HTMLResponse(_callback_html(origin, type="chat_connected", provider=provider))
    except BaseAppException as e:
        error = e.code
    except Exception:
        # OAuth 팝업 콜백 경계 — 무엇이 깨져도 팝업이 결과를 알리고 닫혀야 한다.
        _log.exception("chat.callback_failed", provider=provider)
        error = "INTERNAL_ERROR"
    # 4xx — 요청 트랜잭션이 롤백되게.
    return HTMLResponse(
        _callback_html(origin, type="chat_error", provider=provider, error=error),
        status_code=status.HTTP_400_BAD_REQUEST,
    )


@router.patch("/{provider}", response_model=ApiResponse[ChatConnectionResponse])
async def update_connection(
    provider: ChatProvider,
    body: UpdateChatConnectionRequest,
    use_case: FromDishka[ChatConnectionsUseCase],
    current_user: UserContext = Depends(get_current_user),
) -> ApiResponse[ChatConnectionResponse]:
    connection = await use_case.update(current_user.id, provider, body.changes())
    return ApiResponse.ok(ChatConnectionResponse.of(provider, connection, True))


@router.post(
    "/{provider}/send-now",
    response_model=ApiResponse[None],
    status_code=status.HTTP_202_ACCEPTED,
)
async def send_now(
    provider: ChatProvider,
    use_case: FromDishka[ChatConnectionsUseCase],
    current_user: UserContext = Depends(get_current_user),
) -> ApiResponse[None]:
    await use_case.send_now(current_user.id, provider)
    return ApiResponse.accepted(None)


@router.delete("/{provider}", response_model=ApiResponse[None])
async def disconnect(
    provider: ChatProvider,
    use_case: FromDishka[ChatConnectionsUseCase],
    current_user: UserContext = Depends(get_current_user),
) -> ApiResponse[None]:
    await use_case.disconnect(current_user.id, provider)
    return ApiResponse.ok(None)


async def _read_limited(request: Request) -> bytes | None:
    """상한을 넘는 본문은 다 읽지 않는다(인증 전 엔드포인트)."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_INTERACTION_BYTES:
            return None
    return bytes(body)


async def _edit(
    messenger: MessengerPort, channel_id: str, message_id: str, message: OutMessage
) -> None:
    try:
        await messenger.edit(channel_id, message_id, message)
    except (MessengerSendError, BaseAppException):
        _log.warning("chat.edit_failed", exc_info=True)


def _callback_html(frontend_origin: str, **message: str) -> str:
    # `<` 를 이스케이프해 값이 script 를 끊지 못하게.
    payload = json.dumps(message).replace("<", "\\u003c")
    origin = json.dumps(frontend_origin)
    return f"""<!DOCTYPE html>
<html><head><title>ARCHIVE</title></head><body><script>
  if (window.opener) {{ window.opener.postMessage({payload}, {origin}); window.close(); }}
  else {{ window.location.href = {origin}; }}
</script></body></html>"""
