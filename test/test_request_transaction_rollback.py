"""실패 응답으로 끝난 요청은 DB 에 아무것도 남기지 않는다 — ASGI 전체 경로 + 실제 DB.

버그: 요청 세션 provider 가 `factory.begin()` 이었다. 예외 핸들러는 dishka ContainerMiddleware
안쪽에서 도메인 예외를 응답으로 바꾸므로 컨테이너는 정상 종료로 보고 커밋했다(처리 안 된 예외도
dishka 가 yield 의 값으로 넘겨 커밋됐다). `POST /todos/batch` 에서 한 건이 없으면 400
TODO_BATCH_FAILED 인데 앞 건의 수정은 커밋됐다.

지금: 클라이언트가 받은 상태 코드가 2xx/3xx 일 때만 커밋
(shared/infrastructure/database/transaction.py).
실패 응답에도 남아야 하는 기록(로그인 실패 횟수 등)은 Redis 라 요청 세션 롤백과 무관하다.
"""
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from _testdb import require_test_db_url
from dishka.integrations.fastapi import FromDishka, inject
from fastapi import BackgroundTasks, FastAPI, HTTPException
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.shared.infrastructure.auth.jwt import create_access_token
from app.shared.infrastructure.config.settings import get_settings

_USER = "usr_txn_rollback"
_TODO = "td_txn_rollback_1"


@pytest.fixture
async def engine(monkeypatch):
    url = require_test_db_url()
    # 앱이 같은 DB 를 쓰게 — create_app 의 세션 팩토리는 get_settings().db.url 로 만든다.
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    eng = create_async_engine(url)
    try:
        async with eng.begin() as c:
            await c.execute(text("DELETE FROM users WHERE id = :u"), {"u": _USER})
            await c.execute(
                text(
                    "INSERT INTO users (id, email, country, timezone, created_at)"
                    " VALUES (:u, 'txn-rollback@example.invalid', 'KR', 'Asia/Seoul', :n)"
                ),
                {"u": _USER, "n": datetime.now(UTC)},
            )
            await c.execute(
                text(
                    "INSERT INTO todos (id, user_id, title, status, date_key, created_at)"
                    " VALUES (:t, :u, 'orig', 'not-start', '2026-12-07', :n)"
                ),
                {"t": _TODO, "u": _USER, "n": datetime.now(UTC)},
            )
    except OSError:
        await eng.dispose()
        get_settings.cache_clear()
        pytest.skip("test DB unavailable")
    yield eng
    async with eng.begin() as c:
        await c.execute(text("DELETE FROM users WHERE id = :u"), {"u": _USER})
    await eng.dispose()
    get_settings.cache_clear()


def _add_probe_routes(app: FastAPI) -> None:
    """쓰고 나서 실패하는 테스트 전용 라우트 — 예외 종류별로 세션이 롤백되는지."""

    async def _write(session: AsyncSession, title: str) -> None:
        await session.execute(
            text("UPDATE todos SET title = :t WHERE id = :id"), {"t": title, "id": _TODO}
        )

    @inject
    async def write_then_crash(session: FromDishka[AsyncSession]) -> dict:
        await _write(session, "CRASH")
        raise RuntimeError("boom")

    @inject
    async def write_then_http_error(session: FromDishka[AsyncSession]) -> dict:
        await _write(session, "HTTP409")
        raise HTTPException(status_code=409, detail="conflict")

    def failing_task() -> None:
        raise RuntimeError("background boom")

    @inject
    async def write_then_failing_background(
        background_tasks: BackgroundTasks, session: FromDishka[AsyncSession]
    ) -> dict:
        await _write(session, "BG")
        background_tasks.add_task(failing_task)
        return {"ok": True}

    app.add_api_route("/__probe/crash", write_then_crash, methods=["POST"])
    app.add_api_route("/__probe/http-error", write_then_http_error, methods=["POST"])
    app.add_api_route("/__probe/background", write_then_failing_background, methods=["POST"])


@pytest.fixture
async def client(engine) -> AsyncIterator[httpx.AsyncClient]:
    from app.main import create_app

    app = create_app()
    _add_probe_routes(app)
    async with app.router.lifespan_context(app):
        # 스트리밍 뒤 BackgroundTask 실패는 응답을 이미 보낸 뒤라 앱 밖으로 다시 던져진다.
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            yield c


async def _title(engine) -> str:
    async with engine.connect() as c:
        return (
            await c.execute(text("SELECT title FROM todos WHERE id = :id"), {"id": _TODO})
        ).scalar_one()


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(_USER)}"}


async def test_batch_partial_failure_commits_nothing(client, engine):
    r = await client.post(
        "/api/v1/todos/batch",
        headers=_auth(),
        json={
            "operations": [
                {"id": _TODO, "patch": {"title": "CHANGED"}},
                {"id": "td_does_not_exist", "patch": {"title": "x"}},
            ]
        },
    )
    assert r.status_code == 400 and r.json()["code"] == "TODO_BATCH_FAILED"
    assert await _title(engine) == "orig"


async def test_batch_success_commits(client, engine):
    r = await client.post(
        "/api/v1/todos/batch",
        headers=_auth(),
        json={"operations": [{"id": _TODO, "patch": {"title": "CHANGED"}}]},
    )
    assert r.status_code == 200
    assert await _title(engine) == "CHANGED"


async def test_unhandled_exception_rolls_back(client, engine):
    r = await client.post("/__probe/crash")
    assert r.status_code == 500 and r.json()["code"] == "INTERNAL_ERROR"
    assert await _title(engine) == "orig"


async def test_http_exception_rolls_back(client, engine):
    r = await client.post("/__probe/http-error")
    assert r.status_code == 409
    assert await _title(engine) == "orig"


async def test_background_task_failure_after_success_response_still_commits(client, engine):
    # 클라이언트는 이미 200 을 받았다 — 응답과 DB 가 어긋나지 않게 커밋한다.
    r = await client.post("/__probe/background")
    assert r.status_code == 200
    assert await _title(engine) == "BG"


async def test_login_failure_counter_survives_failed_responses(client, engine):
    """실패 응답에도 남아야 하는 쓰기 — 로그인 실패 횟수(Redis)는 401 마다 쌓여 잠금에 이른다."""
    settings = get_settings()
    email = f"txn-lock-{uuid.uuid4().hex[:8]}@example.com"
    redis = Redis.from_url(settings.redis.auth_url, decode_responses=True)
    try:
        try:
            await redis.ping()
        except OSError:
            pytest.skip("test Redis unavailable")
        body = {"email": email, "password": "wrong-password-1"}
        for _ in range(settings.auth.login_max_attempts):
            r = await client.post("/api/v1/auth/login", json=body)
            assert r.status_code == 401
        r = await client.post("/api/v1/auth/login", json=body)
        assert r.status_code == 429 and r.json()["code"] == "AUTH_LOGIN_RATE_LIMITED"
    finally:
        async for key in redis.scan_iter(f"auth:login:fail:{email}:*"):
            await redis.delete(key)
        await redis.aclose()
