"""`POST /auth/token/refresh` — 응답에 `/auth/me` 와 같은 사용자 객체 + `Cache-Control: no-store`.

- `data.accessToken` 은 그대로(하위 호환), `data.user` 가 추가된다.
  형태는 `/auth/me` 의 `data` 와 같다.
- 사용자는 유스케이스가 지운 계정 확인에서 이미 읽은 것을 쓴다(추가 조회 없음).
- grace window(동시 refresh)로 새 쿠키가 없을 때도 사용자는 실린다.
- 토큰·개인정보를 담은 응답이라 `Cache-Control: no-store`.
- rotation·재사용 감지는 `SessionService.rotate()` 그대로 — 여기서는 결과 형태만 본다.
"""

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from dishka import Provider, Scope, make_async_container, provide
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI

from app.auth.application.use_cases.refresh_token import RefreshTokenUseCase
from app.auth.presentation.responses.responses import UserResponse
from app.auth.presentation.router import router as auth_router
from app.user.domain.models.user import User
from app.user.domain.models.value_objects import Email


def _user() -> User:
    return User(
        id="usr_r",
        email=Email("me@example.com"),
        password_hash=None,
        country="KR",
        region=None,
        timezone="Asia/Seoul",
        display_name="민수",
        created_at=datetime(2026, 11, 17, tzinfo=UTC),
    )


class _Users:
    def __init__(self) -> None:
        self.lookups = 0

    async def find_by_id(self, id):
        self.lookups += 1
        return _user() if id == "usr_r" else None


class _Svc:
    def __init__(self, new_refresh: str) -> None:
        self.new_refresh = new_refresh

    async def rotate(self, raw, meta):
        return SimpleNamespace(
            refresh_token=self.new_refresh,
            session_id="sess_1",
            user_id="usr_r",
            issued_at=time.time(),
        )


def _app(use_case: RefreshTokenUseCase) -> FastAPI:
    class _P(Provider):
        scope = Scope.REQUEST

        @provide
        def refresh_use_case(self) -> RefreshTokenUseCase:
            return use_case

    app = FastAPI()
    app.include_router(auth_router, prefix="/api/v1")
    setup_dishka(make_async_container(_P()), app=app)
    return app


async def _refresh(app: FastAPI) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://t", cookies={"refresh_token": "sess_1.secret"}
    ) as client:
        return await client.post("/api/v1/auth/token/refresh")


@pytest.mark.parametrize(("new_refresh", "sets_cookie"), [("sess_1.new", True), ("", False)])
async def test_refresh_response_carries_me_user_and_no_store(new_refresh, sets_cookie):
    users = _Users()
    uc = RefreshTokenUseCase(_Svc(new_refresh), users)  # type: ignore[arg-type]

    res = await _refresh(_app(uc))

    assert res.status_code == 200
    data = res.json()["data"]
    assert isinstance(data["accessToken"], str) and data["accessToken"]
    me = UserResponse.from_entity(_user()).model_dump(by_alias=True)
    assert data["user"] == me
    assert data["user"]["displayName"] == "민수"
    assert res.headers["cache-control"] == "no-store"
    assert ("refresh_token=" in res.headers.get("set-cookie", "")) is sets_cookie
    assert users.lookups == 1  # 지운 계정 확인에서 읽은 사용자를 그대로 쓴다


async def test_use_case_result_contains_user():
    out = await RefreshTokenUseCase(_Svc("sess_1.new"), _Users()).execute("sess_1.x", None)  # type: ignore[arg-type]
    assert out["user"].id == "usr_r"
    assert out["refresh_token"] == "sess_1.new"
