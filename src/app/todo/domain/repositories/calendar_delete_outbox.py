from abc import ABC, abstractmethod


class ICalendarDeleteOutboxRepository(ABC):
    """지울 Google 일정 — 할 일을 지우는 트랜잭션에 함께 적고, 워커가 커밋된 뒤 지운다."""

    @abstractmethod
    async def add(
        self, user_id: str, google_event_id: str, *, after_push: bool = False
    ) -> None:
        """after_push: 할 일은 살아 있어 다른 push 가 이 일정을 이어 붙이는 중일 수 있다 —
        그 push 가 끝나 취소할 수 있게 조금 뒤에 지운다."""
        ...

    @abstractmethod
    async def add_by_todo(self, user_id: str, todo_id: str) -> None:
        """일정 id 를 모를 때 — 그 할 일이 만든 일정이 있으면 찾아 지운다."""
        ...

    @abstractmethod
    async def cancel(self, user_id: str, google_event_id: str) -> bool:
        """아직 지우지 않았으면 취소하고 True. 지우는 중이면 끝나기를 기다려 답한다."""
        ...

    @abstractmethod
    async def cancel_by_todo(self, user_id: str, todo_id: str) -> bool:
        """`add_by_todo` 의 취소 — 답은 `cancel` 과 같다."""
        ...

    @abstractmethod
    async def pending_event_ids(self, user_id: str) -> set[str]: ...

    @abstractmethod
    async def pending_todo_ids(self, user_id: str) -> set[str]: ...
