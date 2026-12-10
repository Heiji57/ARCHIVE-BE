"""경로별 본문 크기 상한(`BodySizeLimitMiddleware`) — 멀티파트를 파싱(디스크 스풀)하기 전에 자른다.

- Content-Length 가 상한을 넘으면 본문을 한 바이트도 읽지 않고 413.
- Content-Length 없는 chunked 전송도 받은 바이트를 세다 넘는 순간 413 — 나머지는 읽지 않는다.
- 응답은 공통 에러 봉투, 코드는 경로에 묶은 도메인 예외(`AVATAR_TOO_LARGE`). 핸들러는 불리지 않는다.
- 상한 안의 업로드와 다른 경로는 그대로 통과한다.
"""

import httpx
import pytest
from fastapi import FastAPI, File, UploadFile

from app.auth.domain.exceptions.exceptions import AvatarTooLargeException
from app.auth.presentation.router import AVATAR_REQUEST_MAX_BYTES
from app.shared.infrastructure.http.body_limit import BodySizeLimitMiddleware

_LIMIT = 1000
_PATH = "/api/v1/upload"


def _app() -> tuple[FastAPI, list[int]]:
    calls: list[int] = []
    app = FastAPI()

    @app.post(_PATH)
    async def upload(file: UploadFile = File(...)) -> dict:  # noqa: B008
        data = await file.read()
        calls.append(len(data))
        return {"size": len(data)}

    @app.post("/api/v1/other")
    async def other(file: UploadFile = File(...)) -> dict:  # noqa: B008
        return {"size": len(await file.read())}

    app.add_middleware(BodySizeLimitMiddleware, limits={_PATH: (_LIMIT, AvatarTooLargeException)})
    return app, calls


class _Chunks:
    """요청 본문 조각 — 몇 개를 실제로 꺼냈는지 센다."""

    def __init__(self, n: int, size: int) -> None:
        self.n, self.size, self.pulled = n, size, 0

    async def __aiter__(self):
        boundary = b"--b\r\n"
        yield boundary + b'Content-Disposition: form-data; name="file"; filename="a.png"\r\n\r\n'
        for _ in range(self.n):
            self.pulled += 1
            yield b"x" * self.size
        yield b"\r\n--b--\r\n"


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


_MULTIPART = {"content-type": "multipart/form-data; boundary=b"}


def _assert_413(resp: httpx.Response) -> None:
    assert resp.status_code == 413
    assert resp.json() == {
        "status": "error",
        "code": "AVATAR_TOO_LARGE",
        "data": None,
        "details": [],
    }


async def test_declared_content_length_over_limit_is_rejected_before_reading_body():
    app, calls = _app()
    body = _Chunks(10, 300)
    async with _client(app) as c:
        resp = await c.post(_PATH, content=body, headers={**_MULTIPART, "content-length": "3200"})
    _assert_413(resp)
    assert body.pulled == 0 and calls == []


async def test_chunked_body_without_content_length_is_cut_while_streaming():
    app, calls = _app()
    body = _Chunks(10, 300)
    async with _client(app) as c:
        req = c.build_request("POST", _PATH, content=body, headers=_MULTIPART)
        assert "content-length" not in req.headers
        assert req.headers.get("transfer-encoding") == "chunked"
        resp = await c.send(req)
    _assert_413(resp)
    assert calls == []
    assert body.pulled < 10  # 넘는 순간 멈췄다 — 나머지 조각은 읽지 않았다


async def test_upload_within_limit_and_other_paths_pass():
    app, calls = _app()
    async with _client(app) as c:
        ok = await c.post(_PATH, files={"file": ("a.png", b"x" * 500, "image/png")})
        other = await c.post("/api/v1/other", files={"file": ("a.png", b"x" * 5000, "image/png")})
    assert ok.status_code == 200 and calls == [500]
    assert other.status_code == 200 and other.json() == {"size": 5000}


@pytest.fixture
def real_app():
    from app.main import app

    return app


async def test_avatar_route_is_capped_before_auth_and_parsing(real_app):
    """실제 앱 배선 — 인증보다 먼저(본문 파싱 전) 413, request id 헤더도 붙는다."""
    size = 64 * 1024
    body = _Chunks(AVATAR_REQUEST_MAX_BYTES // size + 2, size)
    async with _client(real_app) as c:
        resp = await c.post("/api/v1/auth/me/avatar", content=body, headers=_MULTIPART)
    _assert_413(resp)
    assert resp.headers.get("x-request-id")
    assert body.pulled < body.n
