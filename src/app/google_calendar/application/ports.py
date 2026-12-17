"""google_calendar 응용 계층이 다른 모듈 기능을 쓰는 좁은 포트."""

from typing import Protocol


class CalendarSyncScheduler(Protocol):
    async def request_sync(self, user_id: str) -> None:
        """이 사용자의 Google 증분 동기화를 백그라운드에 맡긴다 — 요청은 기다리지 않는다.

        짧은 시간 안의 중복 요청은 한 번만 맡긴다. 맡기지 못해도 예외를 내지 않는다(조회는 계속).
        """
        ...


class TrashedTodosNotice(Protocol):
    async def todos_trashed(self, user_id: str, count: int) -> None:
        """Google 에서 지운 일정 n개의 할 일을 휴지통으로 옮겼다 — 동기화 한 번에 알림 하나."""
        ...
