"""`Server-Timing` 응답 헤더 — 브라우저 Network 탭에서 "네트워크 vs 서버" 시간을 나눠 보게.

`Server-Timing: app;dur=<ms>, db;dur=<ms>`
- `app`: 이 미들웨어가 요청을 받은 때부터 응답 헤더를 내보낼 때까지(= 서버가 만든 TTFB).
- `db`: 그 사이 SQL 실행 시간의 합. 쿼리가 없으면 생략한다.

응답 헤더 시점에 값을 확정하므로 SSE 같은 스트리밍 응답은 "연결 수립까지" 만 잰다.
요청 세션 커밋은 응답 상태를 보고 응답 뒤에 일어나므로(`database/transaction.py`) 포함되지 않는다.

순수 ASGI 미들웨어 — 본문 스트리밍을 막지 않는다. DB 시간은 요청마다 만든 누적기를
ContextVar 에 두고, SQLAlchemy 커서 이벤트가 거기 더한다. SQLAlchemy 비동기 엔진은
드라이버 greenlet 에 호출 쪽 contextvars 를 넘겨주므로 요청 컨텍스트에서 그대로 보인다.
요청 밖(워커·lifespan)의 쿼리는 누적기가 없어 무시된다.
"""

import time
from contextvars import ContextVar
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SERVER_TIMING_HEADER = b"server-timing"
_QUERY_START_KEY = "server_timing_query_start"


class _DbTimer:
    __slots__ = ("seconds",)

    def __init__(self) -> None:
        self.seconds = 0.0


_db_timer: ContextVar[_DbTimer | None] = ContextVar("server_timing_db", default=None)


def _before_cursor_execute(conn: Any, *_: Any) -> None:
    if _db_timer.get() is not None:
        conn.info.setdefault(_QUERY_START_KEY, []).append(time.perf_counter())


def _after_cursor_execute(conn: Any, *_: Any) -> None:
    timer = _db_timer.get()
    starts = conn.info.get(_QUERY_START_KEY)
    if timer is None or not starts:
        return
    timer.seconds += time.perf_counter() - starts.pop()


def _handle_error(context: Any) -> None:
    # 실패한 쿼리는 after_cursor_execute 가 오지 않는다 — 시작 시각만 버려 짝을 맞춘다.
    starts = context.connection.info.get(_QUERY_START_KEY) if context.connection else None
    if starts:
        starts.pop()


def instrument_engine(engine: AsyncEngine | Engine) -> None:
    """이 엔진의 SQL 실행 시간을 요청별 `db;dur` 에 더하게 한다. 엔진을 만든 곳에서 한 번 호출."""
    sync_engine = engine.sync_engine if isinstance(engine, AsyncEngine) else engine
    event.listen(sync_engine, "before_cursor_execute", _before_cursor_execute)
    event.listen(sync_engine, "after_cursor_execute", _after_cursor_execute)
    event.listen(sync_engine, "handle_error", _handle_error)


def _format(app_seconds: float, db_seconds: float) -> bytes:
    parts = [f"app;dur={app_seconds * 1000:.1f}"]
    if db_seconds > 0:
        parts.append(f"db;dur={db_seconds * 1000:.1f}")
    return ", ".join(parts).encode("latin-1")


class ServerTimingMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        timer = _DbTimer()
        token = _db_timer.set(timer)

        async def send_with_timing(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append(
                    (SERVER_TIMING_HEADER, _format(time.perf_counter() - started, timer.seconds))
                )
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_timing)
        finally:
            _db_timer.reset(token)
