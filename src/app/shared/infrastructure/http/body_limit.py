"""경로별 요청 본문 크기 상한 — 본문을 파싱(멀티파트 → 디스크 스풀)하기 **전에** 자른다.

`UploadFile = File(...)` 은 FastAPI 가 핸들러를 부르기 전에 본문 전체를 읽어 임시 파일에 쌓는다.
핸들러 안의 크기 검사는 이미 다 받은 뒤라 늦고, chunked 전송은 Content-Length 가 없다.

순수 ASGI 미들웨어:
- Content-Length 가 상한을 넘으면 본문을 읽지 않고 바로 413.
- 아니면 `receive` 를 감싸 실제로 들어온 바이트를 센다. 넘는 순간 413 을 보내고 앱에는
  `http.disconnect` 를 돌려 파싱을 멈춘다. 그 뒤 앱이 보내는 응답·예외는 버린다(이미 응답함).

응답은 앱 공통 에러 봉투(`to_http_response`)로, 코드는 경로마다 넘겨받은 도메인 예외의 코드.
RequestContextMiddleware 보다 안쪽에 둬야 413 에도 request id·CORS 헤더가 붙는다.
"""

from collections.abc import Mapping

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.shared.domain.exceptions.base import BaseAppException
from app.shared.infrastructure.errors.handler import (
    api_version_of,
    log_error_response,
    to_http_response,
)

_log = structlog.get_logger(__name__)


class BodySizeLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        limits: Mapping[str, tuple[int, type[BaseAppException]]],
    ) -> None:
        """limits = {정확한 경로: (최대 바이트, 넘었을 때 낼 도메인 예외)}."""
        self.app = app
        self._limits = dict(limits)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self._limits.get(scope.get("path", "")) if scope["type"] == "http" else None
        if limit is None:
            await self.app(scope, receive, send)
            return
        max_bytes, exc_type = limit
        path: str = scope["path"]

        async def reject() -> None:
            exc = exc_type()
            response = to_http_response(exc, api_version_of(path))
            log_error_response(exc, response.status_code)
            await response(scope, _drain, send)

        declared = _content_length(scope)
        if declared is not None and declared > max_bytes:
            await reject()
            return

        received = 0
        rejected = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, rejected
            if rejected:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > max_bytes and not response_started:
                    rejected = True
                    await reject()
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if rejected:
                return  # 413 을 이미 보냈다 — 앱이 파싱 중단 뒤 만든 응답은 버린다
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not rejected:
                raise
            # 본문을 끊은 뒤 앱 쪽에서 난 예외(ClientDisconnect 등) — 응답은 이미 나갔다.
            _log.debug("body_limit.app_error_after_reject", path=path, exc_info=True)


def _content_length(scope: Scope) -> int | None:
    for key, value in scope.get("headers", []):
        if key == b"content-length":
            text = value.decode("latin-1").strip()
            return int(text) if text.isdigit() else None
    return None


async def _drain() -> Message:
    # 413 응답(JSONResponse)이 receive 를 부를 일은 없지만 시그니처를 맞춘다.
    return {"type": "http.disconnect"}
