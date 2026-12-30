"""AI 모듈이 다른 모듈의 기능을 쓰는 좁은 포트.

AI 는 할 일·회고 테이블에 직접 쓰지 않는다 — 쓰기는 할 일 모듈의 묶음 수정 규칙을 그대로
타야 한다(반복 회차, Google push, 임베딩). 그렇다고 응용 계층이 다른 모듈의 유스케이스를
직접 부르지도 않도록(develop.md §13), 필요한 동작만 여기 Protocol 로 정의하고 구현은
`ai/infrastructure/adapters/` 가 맡는다.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol

from app.ai.domain.models.agent import ModelMessage, ModelTurn, ToolSpec
from app.ai.domain.models.snapshots import TodoSnapshot


class TodoPort(Protocol):
    async def list_on(self, user_id: str, date_key: str) -> list[TodoSnapshot]:
        """그날의 할 일(반복 회차 펼침, 취소 회차 제외)."""
        ...

    async def list_overdue(
        self,
        user_id: str,
        tz: str,
        limit: int,
        today: str | None = None,
        since: str | None = None,
    ) -> list[TodoSnapshot]:
        """지난 마감의 끝내지 않은 일(오래된 순). since 면 마감(없으면 날짜)이 그날 이후인 것만."""
        ...

    async def get(self, user_id: str, todo_id: str) -> TodoSnapshot | None:
        """가상 반복 회차 id 도 받는다."""
        ...

    async def apply_patch(
        self,
        user_id: str,
        todo_id: str,
        patch: dict[str, Any],
        observe: bool = True,
        source: str | None = None,
    ) -> str:
        """PATCH /todos/{id} 규칙으로 바꾼다. 바뀐 할 일 id(가상 회차면 새 예외 row id).

        observe=False 면 행동 학습에 알리지 않는다 — 되돌리기는 사용자의 새 행동이 아니라
        앞선 적용을 지우는 것이라(옮김·시간 정함이 두 번 세지지 않게). source 는 적용 출처
        ("suggestion:{id}" | "proposal:{id}") — 학습 기록에 붙어 되돌리면 지운다."""
        ...

    async def list_range(self, user_id: str, from_key: str, to_key: str) -> list[TodoSnapshot]:
        """기간의 할 일(반복 회차 펼침). Google 일정도 pull-sync 로 할 일이 되어 함께 나온다."""
        ...

    async def create(
        self,
        user_id: str,
        title: str,
        date_key: str,
        start_time: datetime | None,
        end_time: datetime | None,
        timezone: str | None,
        origin: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        """POST /todos 규칙으로 만든다(기본 캘린더·Google 자동 보내기 설정 포함). 새 id."""
        ...

    async def delete(self, user_id: str, todo_id: str) -> None:
        """DELETE /todos/{id}(이번 회차) 규칙으로 지운다(Google 일정 정리 포함)."""
        ...

    async def restore(self, user_id: str, todo_id: str) -> bool:
        """휴지통에서 되살린다(휴지통 API 와 같은 후속 작업). 휴지통에 없으면 False."""
        ...

    async def search(self, user_id: str, query: str, limit: int) -> list[TodoSnapshot]:
        """제목·설명 전문 검색 — 기간을 모를 때."""
        ...

    async def mark_origin(self, user_id: str, todo_id: str, origin: str) -> None:
        """출처가 비어 있을 때만 채운다 — 오염된 제안이 글(제목·태그)을 바꾼 할 일."""
        ...


class CommitPort(Protocol):
    async def messages_on(self, user_id: str, day: date) -> list[str]:
        """그날 본인 커밋 메시지. GitHub 미연결·실패면 빈 목록."""
        ...

    async def list_range(self, user_id: str, from_day: date, to_day: date) -> list[dict[str, Any]]:
        """기간 본인 커밋 [{date, repository, message, own}]. 미연결·실패면 빈 목록.
        own=False 는 작성자가 본인인지 가릴 수 없는 커밋(committer 로만 맞음)."""
        ...


class RetroPort(Protocol):
    async def search(self, user_id: str, query: str, limit: int) -> list[dict[str, Any]]:
        """회고 검색 [{id, date, type, title, excerpt, origin}].
        origin 은 user | ai_commit | ai_tainted."""
        ...

    async def list_range(self, user_id: str, start: date, end: date) -> list[dict[str, Any]]:
        """기간(양끝 포함) 안의 회고 [{id, date, type, title, origin, folder_id}] — 날짜순."""
        ...

    async def find(self, user_id: str, date_key: str, retro_type: str) -> dict[str, Any] | None:
        """그날 그 종류의 회고 {id, date, type, title, content, origin} 또는 None."""
        ...

    async def get_template(self, user_id: str, retro_type: str) -> str:
        """지금 쓰는 템플릿 본문 — 활성 → 기본 → 앱 표준 순."""
        ...

    async def update_content(
        self, user_id: str, entry_id: str, content: str, origin: str | None = None
    ) -> None:
        """본문만 바꾼다(PUT /entries/{id} 규칙·후속 작업). origin 은 비어 있을 때만 채운다."""
        ...

    async def create_draft(
        self,
        user_id: str,
        date_key: str,
        content: str,
        origin: str | None = None,
        retro_type: str = "daily",
    ) -> str:
        """그날 회고를 만든다(POST /entries 규칙). 새 id. 이미 있으면 그 규칙의 오류.
        origin(`ai_tainted`·`ai_commit`)을 주면 회고에 출처로 남긴다.
        이후 차례가 '내 글' 로 읽지 않게."""
        ...

    async def get(self, user_id: str, entry_id: str) -> dict[str, Any] | None:
        """`find` 와 같은 모양 또는 없으면 None."""
        ...

    async def delete(self, user_id: str, entry_id: str) -> None:
        """휴지통으로(DELETE /entries/{id} 규칙)."""
        ...

    async def restore(self, user_id: str, entry_id: str) -> bool:
        """휴지통에서 되살린다. 휴지통에 없거나 그 날짜에 새 회고가 생겼으면 False."""
        ...


class TagPort(Protocol):
    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        """[{name, count}] — 많이 쓰는 순."""
        ...

    async def rename(self, user_id: str, name: str, new_name: str) -> None:
        """PATCH /todos/tags/{name} 규칙 — new_name 이 이미 있으면 합쳐진다."""
        ...

    async def delete(self, user_id: str, name: str) -> dict[str, Any]:
        """모든 할 일에서 뺀다(DELETE /todos/tags/{name} 규칙). `restore` 에 넘길 기록."""
        ...

    async def restore(self, user_id: str, deleted: dict[str, Any]) -> None:
        """`delete` 가 돌려준 기록으로 태그·색·순서를 되살린다."""
        ...


class FolderPort(Protocol):
    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        """[{id, name, parent_id}]"""
        ...

    async def ensure(self, user_id: str, name: str) -> str:
        """최상위에 그 이름의 폴더 id — 없으면 만든다."""
        ...

    async def locate(self, user_id: str, retro_type: str, retro_id: str) -> dict[str, Any] | None:
        """{title, folder_id} — daily 는 일간 회고, 그 밖은 AI 요약에서 찾는다. 없으면 None."""
        ...

    async def move(
        self, user_id: str, retro_type: str, retro_id: str, folder_id: str | None
    ) -> None:
        """PATCH /entries/{id}/folder 규칙."""
        ...


class SummaryPort(Protocol):
    async def list_range(
        self, user_id: str, summary_type: str | None, start: date, end: date
    ) -> list[dict[str, Any]]:
        """기간과 겹치는 완료된 AI 요약 [{id, type, from, to, folder_id, text}] — 최신순."""
        ...

    async def get(self, user_id: str, summary_id: str) -> dict[str, Any] | None: ...

    async def plan(self, user_id: str, summary_type: str, day: date) -> dict[str, Any]:
        """day 가 든 기간의 요약을 만들면 어떻게 되는지 — {from, to, current, busy, used, limit,
        retry_after_seconds}. current = 이미 완성된 요약 {id, text, edited} 또는 None, busy = 지금
        만드는 중. used/limit 은 최근 7일 생성 횟수."""
        ...

    async def generate(self, user_id: str, summary_type: str, day: date, force: bool) -> str:
        """요약 생성을 시작한다(POST /summaries/generate 규칙·한도). 요약 id.
        force 면 완성된 요약도 다시 만든다. 완료는 요약 화면의 SSE 로 알린다."""
        ...


class TopicPort(Protocol):
    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        """[{id, name, description, has_digest}] — 임베딩 매칭(외부 API)은 부르지 않는다."""
        ...

    async def digest(self, user_id: str, topic_id: str) -> dict[str, Any] | None:
        """{content, up_to} — 정리한 적 없으면 content None, 주제가 없으면 None."""
        ...


class CalendarPort(Protocol):
    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        """사용자 캘린더 [{id, name, default, push_to_google}]"""
        ...


class NotificationPort(Protocol):
    async def recent(self, user_id: str, limit: int, unread_only: bool) -> list[dict[str, Any]]:
        """[{title, message, category, read, at}] — 최신순."""
        ...


class PublishPort(Protocol):
    async def target(self, user_id: str) -> dict[str, Any] | None:
        """회고를 보낼 저장소 {repository, private}. 정하지 않았으면 None."""
        ...

    async def push(self, user_id: str, entry_id: str) -> dict[str, Any]:
        """회고 하나를 커밋한다(POST /github/retrospectives/push 규칙). {html_url, commit_sha}."""
        ...


@dataclass(frozen=True)
class WorkspacePorts:
    """할 일·회고·커밋 밖의 모듈. 없는 포트의 도구는 모델에게 넘기지 않는다."""

    tags: TagPort | None = None
    folders: FolderPort | None = None
    summaries: SummaryPort | None = None
    topics: TopicPort | None = None
    calendars: CalendarPort | None = None
    notifications: NotificationPort | None = None
    publish: PublishPort | None = None


class ChatModelPort(Protocol):
    async def generate(
        self, system: str, history: list[ModelMessage], tools: list[ToolSpec]
    ) -> ModelTurn:
        """한 차례. 도구를 부르려면 calls 를, 끝났으면 text 를 돌려준다."""
        ...


class EventSink(Protocol):
    async def emit(self, event: dict[str, Any]) -> None:
        """대화 SSE 이벤트 — step(진행 문장) · delta(답 글자) · proposal · questions
        (회고 인터뷰) · done · error."""
        ...
