"""chat 포트 → 할 일. 읽기는 기간 조회 유스케이스, 쓰기는 AI 모듈이 쓰는 할 일 포트를 그대로 탄다
(묶음 수정 규칙·Google push·임베딩이 한곳에 있게)."""

from datetime import date

from app.ai.application.ports import TodoPort
from app.chat.application.ports import ChatTodo
from app.todo.application.dtos.queries import GetTodosByRangeQuery
from app.todo.application.use_cases.get_todos_by_range import GetTodosByRangeUseCase
from app.todo.domain.models.todo import Todo
from app.todo.domain.repositories.repository import ITodoRepository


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
        s = await self._todos.get(user_id, todo_id)
        if s is None:
            return None
        return ChatTodo(
            id=s.id,
            key=s.id,
            title=s.title,
            date_key=s.date_key,
            status=s.status,
            start=s.start_time,
            end=s.end_time,
        )

    async def set_status(self, user_id: str, todo_id: str, status: str) -> str:
        return await self._todos.apply_patch(user_id, todo_id, {"status": status})

    async def create(self, user_id: str, title: str, date_key: str) -> str:
        return await self._todos.create(user_id, title, date_key, None, None, None)

    async def delete(self, user_id: str, todo_id: str) -> None:
        await self._todos.delete(user_id, todo_id)
