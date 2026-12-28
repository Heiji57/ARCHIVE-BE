"""chat 포트 → 할 일. 읽기는 기간 조회 유스케이스, 쓰기는 AI 모듈이 쓰는 할 일 포트를 그대로 탄다
(묶음 수정 규칙·Google push·임베딩이 한곳에 있게)."""

from dataclasses import replace
from datetime import date

from app.ai.application.ports import TodoPort
from app.chat.application.ports import ChatTodo
from app.todo.application.dtos.queries import GetTodosByRangeQuery
from app.todo.application.use_cases.get_todos_by_range import GetTodosByRangeUseCase
from app.todo.domain.models.todo import Todo
from app.todo.domain.models.value_objects import TaskStatus
from app.todo.domain.repositories.repository import ITodoRepository
from app.todo.domain.utils.recurrence import (
    generate_slots_from,
    is_virtual_id,
    make_virtual,
    parse_virtual_id,
)


def _to_chat_todo(t: Todo) -> ChatTodo:
    # 반복 회차는 가상이었다가 예외 row 가 되며 id 가 바뀐다 — (시리즈, 원래 날짜)는 그대로다.
    key = f"{t.series_id}:{t.original_date_key}" if t.series_id and t.original_date_key else t.id
    return ChatTodo(
        id=t.id,
        key=key,
        title=t.title,
        date_key=t.date_key,
        status=t.status.value,
        start=t.start_time,
        end=t.end_time,
    )


class ChatTodoAdapter:
    def __init__(self, todo_repo: ITodoRepository, todos: TodoPort) -> None:
        self._repo = todo_repo
        self._todos = todos

    async def list_between(self, user_id: str, from_day: date, to_day: date) -> list[ChatTodo]:
        found = await GetTodosByRangeUseCase(self._repo).execute(
            GetTodosByRangeQuery(
                user_id=user_id, from_date=from_day.isoformat(), to_date=to_day.isoformat()
            )
        )
        return [_to_chat_todo(t) for t in found]

    async def get(self, user_id: str, todo_id: str) -> ChatTodo | None:
        if is_virtual_id(todo_id):
            todo = await self._occurrence(user_id, *parse_virtual_id(todo_id))
        else:
            todo = await self._repo.find_by_id(todo_id, user_id)
        if todo is None or todo.status == TaskStatus.CANCELLED:
            return None
        return replace(_to_chat_todo(todo), id=todo_id)

    async def _occurrence(self, user_id: str, base_id: str, slot: str) -> Todo | None:
        """가상 회차 id 가 지금 가리키는 것 — 고친 행, 없으면 규칙이 아직 만드는 회차."""
        base = await self._repo.find_series_base(base_id, user_id)
        if base is None or base.recurrence_rule is None:
            return None
        for exc in await self._repo.find_exceptions_batch(user_id, [base_id], slot, slot):
            if exc.original_date_key == slot:
                return exc
        # "이후 모두 삭제" 는 규칙의 끝만 당기고 행을 남기지 않는다.
        if not generate_slots_from(base.recurrence_rule, base.date_key, slot, slot):
            return None
        return make_virtual(base, slot)

    async def set_status(self, user_id: str, todo_id: str, status: str) -> str:
        return await self._todos.apply_patch(user_id, todo_id, {"status": status})

    async def create(self, user_id: str, title: str, date_key: str) -> str:
        return await self._todos.create(user_id, title, date_key, None, None, None)

    async def delete(self, user_id: str, todo_id: str) -> None:
        await self._todos.delete(user_id, todo_id)
