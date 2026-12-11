"""요청 스코프 DB 세션의 끝 — 커밋할지 롤백할지 정한다.

`factory.begin()` 을 dishka 제너레이터 provider 에 그대로 쓰면 안 된다:
- dishka 는 스코프를 닫을 때 예외를 `asend(exception)` 으로 **값으로** 넘긴다(throw 아님) —
  `async with factory.begin()` 블록은 정상 종료로 보고 커밋한다.
- 앱의 예외 핸들러(도메인 예외·검증 실패·HTTPException)는 dishka `ContainerMiddleware` **안쪽**
  에서 예외를 응답으로 바꾸므로 컨테이너는 예외 없이 닫힌다 — 400 을 받았는데 앞선 쓰기가 커밋된다.

그래서 HTTP 요청은 **클라이언트가 실제로 받은 상태 코드**로 정한다: 2xx/3xx 응답을 시작했으면
커밋, 4xx/5xx 거나 응답을 시작하지 못했으면(처리 안 된 예외) 롤백. 상태 코드는
`RequestContextMiddleware` 가 `http.response.start` 를 보낼 때 `scope["state"]` 에 남긴다.
성공 응답을 이미 보낸 뒤의 예외(BackgroundTasks 실패, 스트리밍 도중 실패)는 커밋한다 — 클라이언트는
이미 성공으로 알고 있다.

실패 응답인데도 남겨야 하는 쓰기(로그인 실패 횟수 등)는 이 세션에 두지 않는다 — 지금은 전부
Redis 다. DB 에 둬야 하면 별도 세션/트랜잭션에서 커밋한다.
"""
from collections.abc import MutableMapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

RESPONSE_STATUS_STATE_KEY = "response_status"


def record_response_status(scope: MutableMapping[str, Any], status: int) -> None:
    """ASGI scope 의 요청 state 에 보낸 응답 상태 코드를 남긴다(`Request.state` 와 같은 dict)."""
    scope.setdefault("state", {})[RESPONSE_STATUS_STATE_KEY] = status


def response_allows_commit(scope: MutableMapping[str, Any]) -> bool:
    """성공(2xx/3xx) 응답을 시작했을 때만 True — 응답이 없으면(처리 안 된 예외) 롤백."""
    status = scope.get("state", {}).get(RESPONSE_STATUS_STATE_KEY)
    return status is not None and status < 400


async def end_transaction(session: AsyncSession, *, commit: bool) -> None:
    if commit:
        await session.commit()
    else:
        await session.rollback()
