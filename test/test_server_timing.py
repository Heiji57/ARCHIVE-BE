"""`Server-Timing` 응답 헤더 (`ServerTimingMiddleware` + `instrument_engine`).

- 모든 HTTP 응답에 `app;dur=<ms>` 가 붙는다.
- 요청 안에서 실행된 SQL 시간은 `db;dur` 로 합산된다 — SQLAlchemy 비동기 엔진이 쓰는
  greenlet 안에서 불려도 요청 컨텍스트의 누적기가 보인다. 쿼리가 없으면 `db` 는 생략.
- 실패한 쿼리(after 이벤트 없음)는 시작 시각만 버려 다음 쿼리 계산이 어긋나지 않는다.
- 요청 밖(워커 등)의 쿼리는 아무 데도 더하지 않는다.
- 스트리밍 응답도 헤더가 붙고 본문은 그대로 흘러간다.
"""

import re
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from sqlalchemy.util import greenlet_spawn

from app.shared.infrastructure.http import server_timing
from app.shared.infrastructure.http.server_timing import ServerTimingMiddleware

_HEADER = re.compile(r"^app;dur=(\d+\.\d)(?:, db;dur=(\d+\.\d))?$")


def _fake_conn() -> SimpleNamespace:
    return SimpleNamespace(info={})


def _run_query(conn: SimpleNamespace, seconds: float) -> None:
    server_timing._before_cursor_execute(conn)
    time.sleep(seconds)
    server_timing._after_cursor_execute(conn)


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/plain")
    async def plain() -> dict:
        return {"ok": True}

    @app.get("/query")
    async def query() -> dict:
        conn = _fake_conn()
        # 비동기 엔진처럼 greenlet 안에서 커서 이벤트가 불린다.
        await greenlet_spawn(_run_query, conn, 0.02)
        await greenlet_spawn(_run_query, conn, 0.01)
        return {"ok": True}

    @app.get("/failed-query")
    async def failed_query() -> dict:
        conn = _fake_conn()
        server_timing._before_cursor_execute(conn)
        server_timing._handle_error(SimpleNamespace(connection=conn))
        assert conn.info[server_timing._QUERY_START_KEY] == []
        _run_query(conn, 0.01)
        return {"ok": True}

    @app.get("/stream")
    async def stream() -> StreamingResponse:
        async def body():
            yield b"a"
            yield b"b"

        return StreamingResponse(body(), media_type="text/plain")

    app.add_middleware(ServerTimingMiddleware)
    return app


async def _get(path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        return await client.get(path)


async def test_app_duration_without_db():
    res = await _get("/plain")
    match = _HEADER.match(res.headers["server-timing"])
    assert match is not None
    assert match.group(2) is None  # 쿼리가 없으면 db 생략


async def test_db_duration_summed_across_greenlet_queries():
    res = await _get("/query")
    match = _HEADER.match(res.headers["server-timing"])
    assert match is not None
    app_ms, db_ms = float(match.group(1)), float(match.group(2))
    assert db_ms >= 30.0  # 20ms + 10ms
    assert app_ms >= db_ms


async def test_failed_query_does_not_skew_next_query():
    res = await _get("/failed-query")
    match = _HEADER.match(res.headers["server-timing"])
    assert match is not None
    assert 10.0 <= float(match.group(2)) < 1000.0


async def test_streaming_response_gets_header_and_full_body():
    res = await _get("/stream")
    assert _HEADER.match(res.headers["server-timing"]) is not None
    assert res.text == "ab"


def test_queries_outside_request_are_ignored():
    conn = _fake_conn()
    _run_query(conn, 0)
    assert server_timing._QUERY_START_KEY not in conn.info
