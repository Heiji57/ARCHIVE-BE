import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, delete, func, or_, select, text, update
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infrastructure.database.soft_delete import INCLUDE_DELETED
from app.todo.domain.models.todo import (
    GOOGLE_IMPORT_ORIGINS,
    RecurrenceRule,
    Todo,
    TodoMeta,
)
from app.todo.domain.models.value_objects import TaskStatus
from app.todo.domain.repositories.repository import (
    ITodoRepository,
    TagCount,
    TodoStatsRaw,
    WeeklyTrendDay,
)
from app.todo.infrastructure.persistence.models.todo_model import TodoModel

# claim(UPDATE todos ... FROM candidates ... RETURNING) 에서 Todo 엔티티 복원용 컬럼.
# candidates 도 id 를 가지므로 RETURNING 에서 반드시 todos. 로 한정(ambiguous 방지).
# 결과 컬럼 라벨은 한정자를 벗은 bare name 이라 _row_to_entity 의 by-name 접근과 호환.
_TODO_RETURNING = (
    "todos.id, todos.user_id, todos.title, todos.status, todos.date_key, "
    "todos.description, todos.start_time, todos.end_time, todos.timezone, "
    "todos.created_at, todos.updated_at, todos.completed_at, "
    "todos.calendar_push_status, todos.google_event_id, todos.push_intent, "
    "todos.push_started_at, todos.sync_attempt_id, todos.push_retry_count, "
    "todos.recurrence_rule, todos.series_id, todos.original_date_key, "
    "todos.original_start_time, todos.master_google_event_id, todos.tags, "
    "todos.due_date_key, todos.calendar_id, todos.external_origin"
)

# base event 를 date_key 조회에서 제외하는 필터
# (recurrence_rule IS NOT NULL AND series_id IS NULL) → base row
_NOT_BASE_FILTER = "NOT (recurrence_rule IS NOT NULL AND series_id IS NULL)"

# "순수" 일반 todo만 남기는 필터 — base row(series_id IS NULL, recurrence_rule NOT NULL)와
# exception row(series_id IS NOT NULL, 반복 인스턴스 실체화분. CANCELLED 포함) 를 모두 제외한다.
# get_todos_by_range/get_todos_by_date 의 "1. 일반 todo" 조회에서 사용: 반복 시리즈의
# base/exception 은 "2. 반복 확장" 단계(find_masters_overlapping + find_exceptions_batch)가
# exc_map 으로 전담한다. 여기서 exception row 를 함께 내보내면 2단계에서 같은 row 가
# 다시 추가돼 응답에 중복 출현하고, CANCELLED exception 은 (api.yaml 에 없는 내부 전용
# 상태값인데도) 그대로 노출된다 — 두 문제 모두 이 필터로 원천 차단한다.
_PLAIN_TODO_FILTER = "series_id IS NULL AND recurrence_rule IS NULL"


def _rule_to_dict(rule: RecurrenceRule | None) -> dict | None:
    if rule is None:
        return None
    d: dict[str, object] = {"unit": rule.unit, "interval": rule.interval, "until": rule.until}
    # 신규 필드는 값이 있을 때만 저장 — 기존 day/week 규칙 JSON 모양을 그대로 유지한다.
    if rule.weekdays is not None:
        d["weekdays"] = list(rule.weekdays)
    if rule.month_week is not None:
        d["month_week"] = rule.month_week
    return d


def _dict_to_rule(d: dict | None) -> RecurrenceRule | None:
    if d is None:
        return None
    weekdays = d.get("weekdays")
    return RecurrenceRule(
        unit=d["unit"],
        interval=d["interval"],
        until=d.get("until"),
        weekdays=tuple(weekdays) if weekdays is not None else None,
        month_week=d.get("month_week"),
    )


# tsquery 구문에서 의미를 갖는 특수문자 — 사용자 입력에 그대로 있으면 문법 오류가 나므로
# 공백으로 치환해 제거한다. 남은 단어들에 접두(prefix) 연산자 :* 를 붙여 자동완성용
# tsquery 를 직접 조립한다(plainto_tsquery 는 완성된 단어만 매칭해 prefix 검색 불가).
_TSQUERY_SPECIAL_RE = re.compile(r"[&|!():<>*'\\]")


def _prefix_tsquery(raw: str) -> str | None:
    cleaned = _TSQUERY_SPECIAL_RE.sub(" ", raw)
    words = cleaned.split()
    if not words:
        return None
    return " & ".join(f"{w}:*" for w in words)


class TodoRepository(ITodoRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(self, todo: Todo) -> Todo:
        # _to_model 은 push 제어 컬럼을 설정하지 않는다 → merge 가 해당 컬럼을 건드리지
        # 않아(미설정 속성 skip) 워커의 push 진행 상태를 보존한다.
        model = self._to_model(todo)
        merged = await self._session.merge(model)
        await self._session.flush()
        if todo.external_origin is not None and merged.external_origin is None:
            # 출처는 merge 가 관리하지 않는다(_to_model 제외 — 지우지 않게). 새로 만든 행이 base 의
            # 출처를 물려받을 때(반복 "following" 분리 등)만 비어 있는 값을 채운다.
            await self.set_external_origin(todo.id, todo.user_id, todo.external_origin)
            await self._session.refresh(merged, ["external_origin"])
        return self._to_entity(merged)

    async def set_external_origin(self, todo_id: str, user_id: str, origin: str) -> None:
        """출처가 비어 있을 때만 채운다 — 이미 있는 출처를 바꾸거나 지우지 않는다.
        예외(신뢰를 낮추는 쪽으로만): google → ai_commit·ai_tainted (AI 제안으로 고친 내 일정),
        ai_commit → ai_tainted."""
        await self._session.execute(
            text(
                "UPDATE todos SET external_origin=:origin"
                " WHERE id=:id AND user_id=:user_id AND (external_origin IS NULL"
                " OR (external_origin='google'"
                " AND CAST(:origin AS text) IN ('ai_commit', 'ai_tainted'))"
                " OR (external_origin='ai_commit' AND CAST(:origin AS text)='ai_tainted'))"
            ),
            {"id": todo_id, "user_id": user_id, "origin": origin},
        )

    async def find_by_id(self, id: str, user_id: str) -> Todo | None:
        result = await self._session.execute(
            select(TodoModel).where(TodoModel.id == id, TodoModel.user_id == user_id)
        )
        model = result.scalar_one_or_none()
        return self._to_entity(model) if model else None

    async def find_by_date_range(self, user_id: str, from_date: str, to_date: str) -> list[Todo]:
        result = await self._session.execute(
            select(TodoModel)
            .where(
                TodoModel.user_id == user_id,
                TodoModel.date_key >= from_date,
                TodoModel.date_key <= to_date,
                # base/exception row 는 반복 확장 로직(find_masters_overlapping +
                # find_exceptions_batch)이 전담 — 여기서 같이 내보내면 중복 노출되고,
                # CANCELLED exception(취소된 슬롯)도 그대로 새 나간다.
                text(_PLAIN_TODO_FILTER),
            )
            .order_by(TodoModel.date_key, TodoModel.created_at)
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def count_open_due(self, user_id: str, today: str) -> tuple[int, int]:
        effective_due = func.coalesce(TodoModel.due_date_key, TodoModel.date_key)
        open_rows = (
            TodoModel.user_id == user_id,
            text("NOT (series_id IS NULL AND recurrence_rule IS NOT NULL)"),
            TodoModel.status.not_in([TaskStatus.DONE.value, TaskStatus.CANCELLED.value]),
        )
        due_today = await self._session.scalar(
            select(func.count())
            .select_from(TodoModel)
            # 마감이 따로 없으면 그날(date_key)이 마감 — 지난 마감과 같은 기준.
            .where(*open_rows, effective_due == today)
        )
        overdue = await self._session.scalar(
            select(func.count()).select_from(TodoModel).where(*open_rows, effective_due < today)
        )
        return int(due_today or 0), int(overdue or 0)

    async def find_filtered(
        self,
        user_id: str,
        *,
        overdue_before: str | None = None,
        overdue_since: str | None = None,
        due_from: str | None = None,
        due_to: str | None = None,
        push_status: str | None = None,
        calendar_ids: list[str] | None = None,
        include_default_calendar: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> list[Todo]:
        effective_due = func.coalesce(TodoModel.due_date_key, TodoModel.date_key)
        stmt = select(TodoModel).where(
            TodoModel.user_id == user_id,
            # 시리즈 base 는 회차가 아니라 규칙 템플릿 — 실체 row(일반 + 예외)만 본다.
            text("NOT (series_id IS NULL AND recurrence_rule IS NOT NULL)"),
            TodoModel.status != TaskStatus.CANCELLED.value,
        )
        if overdue_before is not None:
            stmt = stmt.where(
                TodoModel.status != TaskStatus.DONE.value,
                effective_due < overdue_before,
            )
        if overdue_since is not None:
            stmt = stmt.where(effective_due >= overdue_since)
        if due_from is not None:
            stmt = stmt.where(TodoModel.due_date_key >= due_from)
        if due_to is not None:
            stmt = stmt.where(TodoModel.due_date_key <= due_to)
        if push_status is not None:
            stmt = stmt.where(TodoModel.calendar_push_status == push_status)
        if calendar_ids is not None:
            in_calendars = TodoModel.calendar_id.in_(calendar_ids)
            stmt = stmt.where(
                or_(in_calendars, TodoModel.calendar_id.is_(None))
                if include_default_calendar
                else in_calendars
            )
        result = await self._session.execute(
            stmt.order_by(effective_due, TodoModel.created_at, TodoModel.id)
            .offset(offset)
            .limit(limit)
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def find_by_date_key(self, user_id: str, date_key: str) -> list[Todo]:
        result = await self._session.execute(
            select(TodoModel)
            .where(
                TodoModel.user_id == user_id,
                TodoModel.date_key == date_key,
                # find_by_date_range 와 동일 정책 — base/exception(CANCELLED 포함) 제외.
                text(_PLAIN_TODO_FILTER),
            )
            .order_by(TodoModel.created_at)
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def find_by_full_text(
        self, user_id: str, query: str, page: int, size: int
    ) -> tuple[list[Todo], int]:
        stmt = (
            select(TodoModel)
            .where(
                TodoModel.user_id == user_id,
                # base event 제외, CANCELLED 예외 row 제외
                text(_NOT_BASE_FILTER),
                TodoModel.status != "cancelled",
            )
            .where(TodoModel.title_tsv.match(query))  # type: ignore[union-attr]
        )
        total = await self._session.scalar(
            select(func.count()).select_from(stmt.subquery())
        )
        result = await self._session.execute(
            stmt.order_by(TodoModel.created_at.desc()).offset((page - 1) * size).limit(size)
        )
        return [self._to_entity(m) for m in result.scalars()], total or 0

    async def delete(self, id: str, user_id: str) -> None:
        model = await self._session.execute(
            select(TodoModel).where(TodoModel.id == id, TodoModel.user_id == user_id)
        )
        row = model.scalar_one_or_none()
        if row:
            await self._session.delete(row)

    # ── 휴지통 ────────────────────────────────────────────────────────────────
    # 시리즈는 base 와 예외 row 가 함께 들어가고 함께 나온다(같은 deleted_at).

    def _series_or_self(self, todo_id: str) -> Any:
        return or_(TodoModel.id == todo_id, TodoModel.series_id == todo_id)

    async def soft_delete(self, id: str, user_id: str, *, with_series: bool = False) -> None:
        where = self._series_or_self(id) if with_series else TodoModel.id == id
        # push 진행 표식도 비운다 — 이미 claim 한 워커의 finalize 가 sync_attempt_id 불일치로
        # no-op 이 되고, 그 사이 새로 만든 Google 일정은 워커가 삭제 outbox 에 적는다.
        await self._session.execute(
            update(TodoModel)
            .where(where, TodoModel.user_id == user_id)
            .values(
                deleted_at=func.now(),
                sync_attempt_id=None,
                calendar_push_status=None,
                # 휴지통에서는 '연동 중이었다' 는 표시로만 쓴다 — 연동을 푸는 중이었거나 끊긴 뒤
                # 남은 일정 id 를 되살리기가 다시 이어 붙이지 않게(claim 은 휴지통 행을 안 본다).
                push_intent=case(
                    (
                        and_(
                            TodoModel.calendar_push_status.is_not(None),
                            TodoModel.push_intent.is_distinct_from("delete"),
                        ),
                        "push",
                    ),
                    else_=None,
                ),
                push_started_at=None,
            )
        )

    async def list_trashed(self, user_id: str) -> list[Todo]:
        result = await self._session.execute(
            select(TodoModel)
            .where(
                TodoModel.user_id == user_id,
                TodoModel.deleted_at.is_not(None),
                TodoModel.series_id.is_(None),  # 시리즈는 base 한 건으로 보인다
            )
            .order_by(TodoModel.deleted_at.desc())
            .execution_options(**INCLUDE_DELETED)
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def find_trashed(self, id: str, user_id: str) -> Todo | None:
        result = await self._session.execute(
            select(TodoModel)
            .where(
                TodoModel.id == id,
                TodoModel.user_id == user_id,
                TodoModel.deleted_at.is_not(None),
                TodoModel.series_id.is_(None),
            )
            .execution_options(**INCLUDE_DELETED)
        )
        model = result.scalar_one_or_none()
        return self._to_entity(model) if model else None

    async def restore(self, id: str, user_id: str, *, keep_link: bool = False) -> None:
        if keep_link:
            linked = TodoModel.push_intent.is_not(None)  # soft_delete 가 남긴 표시
            # 시리즈의 취소한 회차는 보내지 않는다(relink_series_exceptions 와 같은 규칙).
            cancelled_slot = and_(TodoModel.series_id.is_not(None), TodoModel.status == "cancelled")
            imported = TodoModel.external_origin.in_(GOOGLE_IMPORT_ORIGINS)
            skip = or_(~linked, cancelled_slot)
            link: dict[str, Any] = {
                "calendar_push_status": case(
                    (skip, None), (imported, "synced"), else_="pending"
                ),
                "push_intent": case((or_(skip, imported), None), else_="push"),
            }
        else:
            # 휴지통에 들어갈 때 Google 일정은 지웠다 — 연동 흔적을 비우고 필요하면 새로 보낸다.
            link = {
                "google_event_id": None,
                "master_google_event_id": None,
                "calendar_push_status": None,
                "push_intent": None,
            }
        await self._session.execute(
            update(TodoModel)
            .where(
                self._series_or_self(id),
                TodoModel.user_id == user_id,
                TodoModel.deleted_at.is_not(None),
            )
            .values(
                deleted_at=None,
                push_retry_count=0,
                **link,
            )
            .execution_options(**INCLUDE_DELETED)
        )

    async def purge(self, id: str, user_id: str) -> list[str]:
        # 휴지통 목록·되살리기와 같이 일반 할 일·시리즈 base 만 — 예외 row id 로 시리즈의 한 회차만
        # 영구 삭제하지 못하게(그 회차가 되살린 시리즈에서 원래 회차로 돌아온다).
        result = await self._session.execute(
            delete(TodoModel)
            .where(
                or_(
                    and_(TodoModel.id == id, TodoModel.series_id.is_(None)),
                    TodoModel.series_id == id,
                ),
                TodoModel.user_id == user_id,
                TodoModel.deleted_at.is_not(None),
            )
            .returning(TodoModel.id)
            .execution_options(**INCLUDE_DELETED)
        )
        return list(result.scalars())

    async def purge_trashed(self, user_id: str | None, before: datetime | None) -> list[str]:
        conditions: list[Any] = [TodoModel.deleted_at.is_not(None)]
        if user_id is not None:
            conditions.append(TodoModel.user_id == user_id)
        if before is not None:
            conditions.append(TodoModel.deleted_at < before)
        result = await self._session.execute(
            delete(TodoModel)
            .where(*conditions)
            .returning(TodoModel.id)
            .execution_options(**INCLUDE_DELETED)
        )
        return list(result.scalars())

    async def find_by_google_event_id(
        self, user_id: str, google_event_id: str
    ) -> Todo | None:
        result = await self._session.execute(
            text(
                f"SELECT {_TODO_RETURNING} FROM todos"
                " WHERE user_id=:user_id AND google_event_id=:google_event_id"
                "   AND deleted_at IS NULL"
                " LIMIT 1"
            ),
            {"user_id": user_id, "google_event_id": google_event_id},
        )
        row = result.first()
        return self._row_to_entity(row) if row else None

    async def find_meta_by_ids(self, user_id: str, ids: list[str]) -> list[TodoMeta]:
        if not ids:
            return []
        # 반복 규칙·캘린더 push 상태 등은 SELECT 하지 않는다 — 주제 매칭이 읽지 않는다.
        result = await self._session.execute(
            select(
                TodoModel.id,
                TodoModel.title,
                TodoModel.date_key,
                TodoModel.status,
                TodoModel.tags,
            ).where(
                TodoModel.user_id == user_id,
                TodoModel.id.in_(set(ids)),
            )
        )
        return [
            TodoMeta(
                id=row.id,
                title=row.title,
                date_key=row.date_key,
                status=TaskStatus(row.status),
                tags=list(row.tags or []),
            )
            for row in result.all()
        ]

    async def find_by_google_event_ids(
        self, user_id: str, google_event_ids: list[str]
    ) -> list[Todo]:
        if not google_event_ids:
            return []
        result = await self._session.execute(
            select(TodoModel).where(
                TodoModel.user_id == user_id,
                TodoModel.google_event_id.in_(set(google_event_ids)),
            )
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def find_owned_ids(self, user_id: str, todo_ids: list[str]) -> set[str]:
        if not todo_ids:
            return set()
        result = await self._session.execute(
            select(TodoModel.id)
            .where(TodoModel.user_id == user_id, TodoModel.id.in_(set(todo_ids)))
            .execution_options(**INCLUDE_DELETED)
        )
        return set(result.scalars())

    async def create_from_calendar_event(self, todo: Todo) -> Todo | None:
        # save()/_to_model() 은 push 제어 컬럼을 의도적으로 제외하므로, Google 원본
        # 이벤트를 이미-synced 상태의 Todo 로 최초 승격할 때는 이 전용 INSERT 를 쓴다.
        # ON CONFLICT (대상 없음): uq_todos_user_google_event — 동시 sync race 로 다른 워커가
        # 먼저 승격한 경우, uq_todos_series_original_date — 그 회차를 이미 고쳐 예외 행이 있는
        # 경우. 둘 다 조용히 skip (None 반환). 대상을 하나로 정하면 다른 쪽 위반이 에러가 되는데,
        # 회차는 두 인덱스(gid·회차)를 함께 가져 어느 쪽이든 "이미 있음"이라 일부러 대상을 비운다.
        rule = todo.recurrence_rule
        rule_json = json.dumps(_rule_to_dict(rule)) if rule else None
        result = await self._session.execute(
            text(
                "INSERT INTO todos ("
                "  id, user_id, title, status, date_key, description,"
                "  start_time, end_time, timezone, created_at, updated_at, completed_at,"
                "  calendar_push_status, google_event_id, push_intent, push_retry_count, tags,"
                "  external_origin, recurrence_rule, series_id, original_date_key,"
                "  original_start_time, master_google_event_id"
                ") VALUES ("
                "  :id, :user_id, :title, :status, :date_key, :description,"
                "  :start_time, :end_time, :timezone, :created_at, :updated_at, :completed_at,"
                "  'synced', :google_event_id, NULL, 0, :tags, :external_origin,"
                "  CAST(:recurrence_rule AS jsonb), :series_id, :original_date_key,"
                "  :original_start_time, :master_google_event_id"
                ") ON CONFLICT DO NOTHING"
                f" RETURNING {_TODO_RETURNING}"
            ),
            {
                "recurrence_rule": rule_json,
                "series_id": todo.series_id,
                "original_date_key": todo.original_date_key,
                "original_start_time": todo.original_start_time,
                "master_google_event_id": todo.master_google_event_id,
                "id": todo.id,
                "user_id": todo.user_id,
                "title": todo.title,
                "status": todo.status.value,
                "date_key": todo.date_key,
                "description": todo.description,
                "start_time": todo.start_time,
                "end_time": todo.end_time,
                "timezone": todo.timezone,
                "created_at": todo.created_at,
                "updated_at": todo.updated_at,
                "completed_at": todo.completed_at,
                "google_event_id": todo.google_event_id,
                "tags": todo.tags,
                "external_origin": todo.external_origin,
            },
        )
        row = result.first()
        return self._row_to_entity(row) if row else None

    async def clear_calendar_link(self, todo_id: str, user_id: str) -> None:
        await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status=NULL, google_event_id=NULL, "
                "push_intent=NULL, push_started_at=NULL, sync_attempt_id=NULL, push_retry_count=0 "
                "WHERE id=:id AND user_id=:user_id"
            ),
            {"id": todo_id, "user_id": user_id},
        )

    # ── Calendar push 상태 관리 (타겟 SQL) ─────────────────────────────────────

    async def mark_for_push(self, todo_id: str, user_id: str) -> None:
        await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status='pending', push_intent='push', "
                "push_retry_count=0, sync_attempt_id=NULL, push_started_at=NULL "
                "WHERE id=:id AND user_id=:user_id"
            ),
            {"id": todo_id, "user_id": user_id},
        )

    async def relink_series_exceptions(
        self, series_id: str, user_id: str, master_google_event_id: str
    ) -> list[Todo]:
        result = await self._session.execute(
            text(
                "UPDATE todos SET master_google_event_id=:gid, google_event_id=NULL,"
                " calendar_push_status=CASE WHEN status='cancelled' THEN NULL ELSE 'pending' END,"
                " push_intent=CASE WHEN status='cancelled' THEN NULL ELSE 'push' END,"
                " push_retry_count=0, sync_attempt_id=NULL, push_started_at=NULL"
                " WHERE series_id=:series_id AND user_id=:user_id AND deleted_at IS NULL"
                f" RETURNING {_TODO_RETURNING}"
            ),
            {"series_id": series_id, "user_id": user_id, "gid": master_google_event_id},
        )
        return [self._row_to_entity(row) for row in result.all()]

    async def mark_for_delete(self, todo_id: str, user_id: str) -> None:
        await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status='pending_delete', push_intent='delete', "
                "push_retry_count=0, sync_attempt_id=NULL, push_started_at=NULL "
                "WHERE id=:id AND user_id=:user_id"
            ),
            {"id": todo_id, "user_id": user_id},
        )

    async def claim_pending_pushes(
        self,
        user_id: str,
        attempt_id: str,
        max_retries: int,
        stuck_before: datetime,
        batch_size: int,
    ) -> list[Todo]:
        result = await self._session.execute(
            text(
                "WITH candidates AS ("
                "  SELECT id FROM todos"
                "  WHERE user_id = :user_id AND deleted_at IS NULL"
                "    AND calendar_push_status IN ('pending','pending_delete','failed','syncing')"
                "    AND push_retry_count < :max_retries"
                # v10: staleness 게이트는 'syncing' 에만 — pending/failed 등은 즉시 claim.
                "    AND (calendar_push_status <> 'syncing'"
                "         OR push_started_at IS NULL OR push_started_at < :stuck_before)"
                "  ORDER BY updated_at"
                "  LIMIT :batch_size"
                "  FOR UPDATE SKIP LOCKED"
                ")"
                " UPDATE todos SET calendar_push_status='syncing', push_started_at=now(),"
                "   sync_attempt_id=:attempt_id"
                " FROM candidates WHERE todos.id = candidates.id"
                f" RETURNING {_TODO_RETURNING}"
            ),
            {
                "user_id": user_id,
                "attempt_id": attempt_id,
                "max_retries": max_retries,
                "stuck_before": stuck_before,
                "batch_size": batch_size,
            },
        )
        return [self._row_to_entity(r) for r in result.all()]

    async def claim_single_pending_push(
        self, todo_id: str, user_id: str, attempt_id: str
    ) -> Todo | None:
        # 즉시 push task 는 요청 트랜잭션 커밋 전에 enqueue 된다. 그 사이 도착하면 행이
        # 요청 txn 에 잠겨 있고 스냅샷상 아직 'pending' 이 아니라, 아래 claim 만으로는
        # (SKIP LOCKED 든 FOR UPDATE 든 상태 필터에서 먼저 탈락) no-op 이 돼 배치 주기까지
        # 반영이 밀린다. 그래서 id 로만 먼저 잠금을 대기해 요청 커밋/롤백을 기다린 뒤,
        # 새 스냅샷을 쓰는 별도 statement 로 claim 한다. 요청이 롤백됐거나 배치가 먼저
        # 가져갔으면(syncing) claim 은 0행. lock_timeout 초과 시 예외 → 배치가 처리.
        await self._session.execute(text("SET LOCAL lock_timeout = '5s'"))
        await self._session.execute(
            text("SELECT 1 FROM todos WHERE id = :id AND user_id = :user_id FOR UPDATE"),
            {"id": todo_id, "user_id": user_id},
        )
        result = await self._session.execute(
            text(
                "WITH candidates AS ("
                "  SELECT id FROM todos"
                "  WHERE id = :id AND user_id = :user_id AND deleted_at IS NULL"
                "    AND calendar_push_status IN ('pending','pending_delete')"
                "  FOR UPDATE SKIP LOCKED"
                ")"
                " UPDATE todos SET calendar_push_status='syncing', push_started_at=now(),"
                "   sync_attempt_id=:attempt_id"
                " FROM candidates WHERE todos.id = candidates.id"
                f" RETURNING {_TODO_RETURNING}"
            ),
            {"id": todo_id, "user_id": user_id, "attempt_id": attempt_id},
        )
        row = result.first()
        return self._row_to_entity(row) if row else None

    async def heartbeat_push(self, todo_id: str, user_id: str, attempt_id: str) -> bool:
        result = await self._session.execute(
            text(
                "UPDATE todos SET push_started_at=now() "
                "WHERE id=:id AND user_id=:user_id AND sync_attempt_id=:attempt_id "
                "RETURNING id"
            ),
            {"id": todo_id, "user_id": user_id, "attempt_id": attempt_id},
        )
        return result.first() is not None

    async def finalize_push_success(
        self, todo_id: str, user_id: str, attempt_id: str, google_event_id: str
    ) -> bool:
        result = await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status='synced', google_event_id=:gid, "
                "push_intent=NULL, push_started_at=NULL, sync_attempt_id=NULL, push_retry_count=0 "
                "WHERE id=:id AND user_id=:user_id AND sync_attempt_id=:attempt_id "
                "RETURNING id"
            ),
            {"id": todo_id, "user_id": user_id, "attempt_id": attempt_id, "gid": google_event_id},
        )
        return result.first() is not None

    async def is_linked_to(self, todo_id: str, user_id: str, google_event_id: str) -> bool:
        result = await self._session.execute(
            text(
                "SELECT google_event_id FROM todos WHERE id=:id AND user_id=:user_id FOR UPDATE"
            ),
            {"id": todo_id, "user_id": user_id},
        )
        return result.scalar_one_or_none() == google_event_id

    async def finalize_delete_success(
        self, todo_id: str, user_id: str, attempt_id: str
    ) -> bool:
        result = await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status=NULL, google_event_id=NULL, "
                "push_intent=NULL, push_started_at=NULL, sync_attempt_id=NULL, push_retry_count=0 "
                "WHERE id=:id AND user_id=:user_id AND sync_attempt_id=:attempt_id "
                "RETURNING id"
            ),
            {"id": todo_id, "user_id": user_id, "attempt_id": attempt_id},
        )
        return result.first() is not None

    async def finalize_push_failure(
        self, todo_id: str, user_id: str, attempt_id: str, retry_count: int
    ) -> bool:
        result = await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status='failed', push_started_at=NULL, "
                "sync_attempt_id=NULL, push_retry_count=:retry_count "
                "WHERE id=:id AND user_id=:user_id AND sync_attempt_id=:attempt_id "
                "RETURNING id"
            ),
            {"id": todo_id, "user_id": user_id, "attempt_id": attempt_id, "retry_count": retry_count},
        )
        return result.first() is not None

    async def bulk_clear_calendar_push(self, user_id: str) -> None:
        # google_event_id 는 의도적으로 보존한다 — calendar_push_status=NULL 이면
        # worker(claim 대상: pending/pending_delete/failed/syncing)가 어차피 이 todo 를
        # 절대 건드리지 않으므로 안전하고, 재연결 시 find_by_google_event_id 의 dedup
        # 키로 재사용돼 같은 이벤트가 중복 todo 로 재생성되는 것을 막는다.
        await self._session.execute(
            text(
                "UPDATE todos SET calendar_push_status=NULL, "
                "push_intent=NULL, push_started_at=NULL, sync_attempt_id=NULL, push_retry_count=0 "
                "WHERE user_id=:user_id AND calendar_push_status IS NOT NULL"
            ),
            {"user_id": user_id},
        )

    async def reset_failed_retry_counts(self, user_id: str) -> None:
        await self._session.execute(
            text(
                "UPDATE todos SET push_retry_count=0 "
                "WHERE user_id=:user_id AND calendar_push_status='failed'"
            ),
            {"user_id": user_id},
        )

    # ── 반복 Todo 전용 ──────────────────────────────────────────────────────────

    async def find_series_base(self, series_id: str, user_id: str) -> Todo | None:
        result = await self._session.execute(
            select(TodoModel).where(
                TodoModel.id == series_id,
                TodoModel.user_id == user_id,
                TodoModel.recurrence_rule.isnot(None),
                TodoModel.series_id.is_(None),
            )
        )
        model = result.scalar_one_or_none()
        return self._to_entity(model) if model else None

    async def find_masters_overlapping(
        self, user_id: str, from_date: str, to_date: str
    ) -> list[Todo]:
        """[from_date, to_date] 와 겹치는 반복 시리즈 base event 목록.

        겹침: base.date_key <= to_date AND (until IS NULL OR until >= from_date).
        JSONB ->>'until' 으로 until 필드 접근 (raw SQL).
        """
        result = await self._session.execute(
            text(
                "SELECT * FROM todos"
                " WHERE user_id = :user_id AND deleted_at IS NULL"
                "   AND recurrence_rule IS NOT NULL"
                "   AND series_id IS NULL"
                "   AND date_key <= :to_date"
                "   AND (recurrence_rule->>'until' IS NULL"
                "        OR recurrence_rule->>'until' >= :from_date)"
            ),
            {"user_id": user_id, "from_date": from_date, "to_date": to_date},
        )
        rows = result.mappings().all()
        return [self._mapping_to_entity(r) for r in rows]

    async def find_occurrences_by_date_range(
        self, user_id: str, from_date: str, to_date: str
    ) -> list[Todo]:
        result = await self._session.execute(
            select(TodoModel).where(
                TodoModel.user_id == user_id,
                TodoModel.series_id.is_not(None),
                TodoModel.date_key >= from_date,
                TodoModel.date_key <= to_date,
            )
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def find_exceptions_batch(
        self, user_id: str, series_ids: list[str], from_date: str, to_date: str
    ) -> list[Todo]:
        """복수 시리즈의 exception row 를 1회 IN 조회로 가져온다."""
        if not series_ids:
            return []
        result = await self._session.execute(
            select(TodoModel).where(
                TodoModel.user_id == user_id,
                TodoModel.series_id.in_(series_ids),
                TodoModel.original_date_key >= from_date,
                TodoModel.original_date_key <= to_date,
            )
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def find_all_exceptions(self, series_id: str, user_id: str) -> list[Todo]:
        result = await self._session.execute(
            select(TodoModel).where(
                TodoModel.series_id == series_id,
                TodoModel.user_id == user_id,
            )
        )
        return [self._to_entity(m) for m in result.scalars()]

    async def upsert_exception(self, todo: Todo) -> Todo:
        """exception row upsert.

        ON CONFLICT (series_id, original_date_key) WHERE series_id IS NOT NULL
        → 충돌 시 모든 콘텐츠 컬럼 UPDATE (push 컬럼은 회차를 취소할 때만 비움).
        """
        rule_json = json.dumps(_rule_to_dict(todo.recurrence_rule)) if todo.recurrence_rule else None
        result = await self._session.execute(
            text(
                "INSERT INTO todos ("
                "  id, user_id, title, status, date_key, description,"
                "  start_time, end_time, timezone, created_at, updated_at, completed_at,"
                "  recurrence_rule, series_id, original_date_key,"
                "  original_start_time, master_google_event_id, tags, due_date_key, calendar_id,"
                "  external_origin"
                ") VALUES ("
                "  :id, :user_id, :title, :status, :date_key, :description,"
                "  :start_time, :end_time, :timezone, :created_at, :updated_at, :completed_at,"
                "  CAST(:recurrence_rule AS jsonb), :series_id, :original_date_key,"
                "  :original_start_time, :master_google_event_id, :tags, :due_date_key,"
                "  :calendar_id, :external_origin"
                ") ON CONFLICT (series_id, original_date_key) WHERE series_id IS NOT NULL"
                " DO UPDATE SET"
                "  title=EXCLUDED.title, status=EXCLUDED.status, date_key=EXCLUDED.date_key,"
                "  description=EXCLUDED.description, start_time=EXCLUDED.start_time,"
                "  end_time=EXCLUDED.end_time, timezone=EXCLUDED.timezone,"
                "  updated_at=now(), completed_at=EXCLUDED.completed_at,"
                "  master_google_event_id=EXCLUDED.master_google_event_id,"
                "  tags=EXCLUDED.tags, due_date_key=EXCLUDED.due_date_key,"
                "  calendar_id=EXCLUDED.calendar_id,"
                "  external_origin=COALESCE(todos.external_origin, EXCLUDED.external_origin),"
                # 취소한 회차는 보낼 것이 없다 — 남은 보내기가 방금 적은 삭제를 취소하지 않게.
                "  calendar_push_status=CASE WHEN EXCLUDED.status='cancelled' THEN NULL"
                "    ELSE todos.calendar_push_status END,"
                "  push_intent=CASE WHEN EXCLUDED.status='cancelled' THEN NULL"
                "    ELSE todos.push_intent END,"
                "  sync_attempt_id=CASE WHEN EXCLUDED.status='cancelled' THEN NULL"
                "    ELSE todos.sync_attempt_id END"
                f" RETURNING {_TODO_RETURNING}"
            ),
            {
                "id": todo.id,
                "user_id": todo.user_id,
                "title": todo.title,
                "status": todo.status.value,
                "date_key": todo.date_key,
                "description": todo.description,
                "start_time": todo.start_time,
                "end_time": todo.end_time,
                "timezone": todo.timezone,
                "created_at": todo.created_at,
                "updated_at": todo.updated_at,
                "completed_at": todo.completed_at,
                "recurrence_rule": rule_json,
                "series_id": todo.series_id,
                "original_date_key": todo.original_date_key,
                "original_start_time": todo.original_start_time,
                "master_google_event_id": todo.master_google_event_id,
                "tags": todo.tags,
                "due_date_key": todo.due_date_key,
                "calendar_id": todo.calendar_id,
                "external_origin": todo.external_origin,
            },
        )
        row = result.first()
        return self._row_to_entity(row)  # type: ignore[arg-type]

    async def delete_exceptions_from(
        self, series_id: str, user_id: str, from_date: str
    ) -> None:
        await self._session.execute(
            text(
                "DELETE FROM todos"
                " WHERE series_id=:series_id AND user_id=:user_id"
                "   AND original_date_key >= :from_date"
            ),
            {"series_id": series_id, "user_id": user_id, "from_date": from_date},
        )

    async def delete_all_exceptions(self, series_id: str, user_id: str) -> None:
        await self._session.execute(
            text(
                "DELETE FROM todos WHERE series_id=:series_id AND user_id=:user_id"
            ),
            {"series_id": series_id, "user_id": user_id},
        )

    # ── Mapping ────────────────────────────────────────────────────────────────

    def _to_model(self, entity: Todo) -> TodoModel:
        # push 제어 컬럼은 의도적으로 제외 — merge 가 해당 속성을 관리하지 않게 하여
        # 워커 push 상태를 보존한다(콘텐츠 save 와 push 상태 쓰기 분리).
        return TodoModel(
            id=entity.id,
            user_id=entity.user_id,
            title=entity.title,
            status=entity.status.value,
            date_key=entity.date_key,
            description=entity.description,
            start_time=entity.start_time,
            end_time=entity.end_time,
            timezone=entity.timezone,
            created_at=entity.created_at,
            updated_at=entity.updated_at,
            completed_at=entity.completed_at,
            recurrence_rule=_rule_to_dict(entity.recurrence_rule),
            series_id=entity.series_id,
            original_date_key=entity.original_date_key,
            original_start_time=entity.original_start_time,
            master_google_event_id=entity.master_google_event_id,
            tags=entity.tags,
            due_date_key=entity.due_date_key,
            calendar_id=entity.calendar_id,
        )

    def _to_entity(self, model: TodoModel) -> Todo:
        return Todo(
            id=model.id,
            user_id=model.user_id,
            title=model.title,
            status=TaskStatus(model.status),
            date_key=model.date_key,
            description=model.description,
            start_time=model.start_time,
            end_time=model.end_time,
            timezone=model.timezone,
            created_at=model.created_at,
            updated_at=model.updated_at,
            completed_at=model.completed_at,
            recurrence_rule=_dict_to_rule(model.recurrence_rule),
            series_id=model.series_id,
            original_date_key=model.original_date_key,
            original_start_time=model.original_start_time,
            master_google_event_id=model.master_google_event_id,
            calendar_push_status=model.calendar_push_status,
            google_event_id=model.google_event_id,
            push_intent=model.push_intent,
            push_started_at=model.push_started_at,
            sync_attempt_id=model.sync_attempt_id,
            push_retry_count=model.push_retry_count,
            tags=model.tags,
            due_date_key=model.due_date_key,
            calendar_id=model.calendar_id,
            deleted_at=model.deleted_at,
            external_origin=model.external_origin,
        )

    def _row_to_entity(self, row: Row) -> Todo:
        m = row._mapping
        raw_rule = m["recurrence_rule"]
        rule = _dict_to_rule(raw_rule) if raw_rule else None
        return Todo(
            id=m["id"],
            user_id=m["user_id"],
            title=m["title"],
            status=TaskStatus(m["status"]),
            date_key=m["date_key"],
            description=m["description"],
            start_time=m["start_time"],
            end_time=m["end_time"],
            timezone=m["timezone"],
            created_at=m["created_at"],
            updated_at=m["updated_at"],
            completed_at=m["completed_at"],
            recurrence_rule=rule,
            series_id=m["series_id"],
            original_date_key=m["original_date_key"],
            original_start_time=m["original_start_time"],
            master_google_event_id=m["master_google_event_id"],
            calendar_push_status=m["calendar_push_status"],
            google_event_id=m["google_event_id"],
            push_intent=m["push_intent"],
            push_started_at=m["push_started_at"],
            sync_attempt_id=m["sync_attempt_id"],
            push_retry_count=m["push_retry_count"],
            tags=list(m["tags"]) if m["tags"] is not None else [],
            due_date_key=m.get("due_date_key"),
            calendar_id=m.get("calendar_id"),
            external_origin=m.get("external_origin"),
        )

    def _mapping_to_entity(self, m: dict) -> Todo:
        """find_masters_overlapping 의 raw text() 결과 매핑용."""
        raw_rule = m.get("recurrence_rule")
        if isinstance(raw_rule, str):
            raw_rule = json.loads(raw_rule)
        rule = _dict_to_rule(raw_rule) if raw_rule else None
        return Todo(
            id=m["id"],
            user_id=m["user_id"],
            title=m["title"],
            status=TaskStatus(m["status"]),
            date_key=m["date_key"],
            description=m["description"],
            start_time=m["start_time"],
            end_time=m["end_time"],
            timezone=m["timezone"],
            created_at=m["created_at"],
            updated_at=m["updated_at"],
            completed_at=m.get("completed_at"),
            recurrence_rule=rule,
            series_id=m.get("series_id"),
            original_date_key=m.get("original_date_key"),
            original_start_time=m.get("original_start_time"),
            master_google_event_id=m.get("master_google_event_id"),
            calendar_push_status=m.get("calendar_push_status"),
            google_event_id=m.get("google_event_id"),
            push_intent=m.get("push_intent"),
            push_started_at=m.get("push_started_at"),
            sync_attempt_id=m.get("sync_attempt_id"),
            push_retry_count=m.get("push_retry_count") or 0,
            tags=list(m.get("tags") or []),
            due_date_key=m.get("due_date_key"),
            calendar_id=m.get("calendar_id"),
            external_origin=m.get("external_origin"),
        )

    # ── Stats ──────────────────────────────────────────────────────────────────

    async def get_todo_stats(
        self,
        user_id: str,
        range_from: str,
        range_to: str,
        week_from: str,
        week_to: str,
        tz: str,
    ) -> TodoStatsRaw:
        _NOT_BASE = "NOT (recurrence_rule IS NOT NULL AND series_id IS NULL) AND deleted_at IS NULL"

        # 1) 상태별 카운트 (range 기준) — cancelled 제외 (get_todos_by_date 와 동일 정책)
        status_rows = await self._session.execute(
            text(
                f"SELECT status, COUNT(*)::int AS cnt FROM todos"
                f" WHERE user_id=:user_id AND date_key BETWEEN :from_d AND :to_d"
                f" AND {_NOT_BASE} AND status != 'cancelled'"
                f" GROUP BY status"
            ),
            {"user_id": user_id, "from_d": range_from, "to_d": range_to},
        )
        total = done_count = in_progress_count = not_start_count = 0
        for row in status_rows:
            cnt = row.cnt
            total += cnt
            if row.status == "done":
                done_count = cnt
            elif row.status == "in-progress":
                in_progress_count = cnt
            elif row.status == "not-start":
                not_start_count = cnt

        # 2) tag 분포 (range 기준). 태그가 여러 개인 todo는 각 태그 버킷에 중복 집계된다.
        tag_rows = await self._session.execute(
            text(
                f"SELECT unnest(tags) AS tag, COUNT(*)::int AS cnt FROM todos"
                f" WHERE user_id=:user_id AND date_key BETWEEN :from_d AND :to_d"
                f" AND cardinality(tags) > 0 AND {_NOT_BASE} AND status != 'cancelled'"
                f" GROUP BY tag ORDER BY cnt DESC"
            ),
            {"user_id": user_id, "from_d": range_from, "to_d": range_to},
        )
        tag_distribution = [TagCount(tag=row.tag, count=row.cnt) for row in tag_rows]

        # 3) weekly_trend: 이번 ISO주, completed_at 로컬 날짜 기준
        trend_rows = await self._session.execute(
            text(
                f"SELECT (completed_at AT TIME ZONE :tz)::date::text AS local_date,"
                f"       COUNT(*)::int AS cnt"
                f" FROM todos"
                f" WHERE user_id=:user_id AND status='done'"
                f"   AND completed_at IS NOT NULL"
                f"   AND (completed_at AT TIME ZONE :tz)::date::text BETWEEN :wfrom AND :wto"
                f"   AND {_NOT_BASE}"
                f" GROUP BY local_date"
            ),
            {"user_id": user_id, "tz": tz, "wfrom": week_from, "wto": week_to},
        )
        weekly_trend = [
            WeeklyTrendDay(date_key=row.local_date, done_count=row.cnt)
            for row in trend_rows
        ]

        return TodoStatsRaw(
            total=total,
            done_count=done_count,
            in_progress_count=in_progress_count,
            not_start_count=not_start_count,
            weekly_trend=weekly_trend,
            tag_distribution=tag_distribution,
        )

    # ── 태그 자동완성 검색 ────────────────────────────────────────────────────────

    async def tag_counts(self, user_id: str) -> dict[str, int]:
        result = await self._session.execute(
            text(
                "SELECT tag, COUNT(*)::int AS cnt FROM todos, unnest(tags) AS tag"
                # 예외 row 는 base 의 태그를 물려받은 같은 시리즈다 — 시리즈는 base 한 건으로 센다.
                " WHERE user_id=:user_id AND status <> 'cancelled' AND series_id IS NULL"
                "   AND deleted_at IS NULL"
                " GROUP BY tag"
            ),
            {"user_id": user_id},
        )
        return {row.tag: row.cnt for row in result}

    async def replace_tag(self, user_id: str, old: str, new: str | None) -> list[str]:
        # 휴지통의 할 일도 바꾼다 — 되살렸을 때 옛 이름·지운 태그가 돌아오지 않게.
        result = await self._session.execute(
            select(TodoModel.id, TodoModel.tags)
            .where(TodoModel.user_id == user_id, TodoModel.tags.contains([old]))
            .execution_options(**INCLUDE_DELETED)
        )
        changed: list[str] = []
        for todo_id, tags in result.all():
            replaced: list[str] = []
            for tag in tags:
                value = new if tag == old else tag
                if value is not None and value not in replaced:
                    replaced.append(value)
            await self._session.execute(
                update(TodoModel)
                .where(TodoModel.id == todo_id)
                .values(tags=replaced)
                .execution_options(**INCLUDE_DELETED)
            )
            changed.append(todo_id)
        return changed

    async def add_tag(
        self, user_id: str, name: str, todo_ids: list[str], max_tags: int
    ) -> list[str]:
        if not todo_ids:
            return []
        result = await self._session.execute(
            update(TodoModel)
            .where(
                TodoModel.user_id == user_id,
                TodoModel.id.in_(todo_ids),
                ~TodoModel.tags.contains([name]),
                func.cardinality(TodoModel.tags) < max_tags,
            )
            .values(tags=func.array_append(TodoModel.tags, name))
            .returning(TodoModel.id)
            .execution_options(synchronize_session=False, **INCLUDE_DELETED)
        )
        return list(result.scalars().all())

    async def search_tags(self, user_id: str, query: str, limit: int) -> list[str]:
        tsquery = _prefix_tsquery(query)
        if tsquery is None:
            return []

        result = await self._session.execute(
            text(
                "SELECT tag, COUNT(*)::int AS cnt FROM todos, unnest(tags) AS tag"
                " WHERE user_id=:user_id AND deleted_at IS NULL"
                "   AND to_tsvector('simple', tag) @@ to_tsquery('simple', :tsquery)"
                " GROUP BY tag"
                " ORDER BY cnt DESC, tag ASC"
                " LIMIT :limit"
            ),
            {"user_id": user_id, "tsquery": tsquery, "limit": limit},
        )
        return [row.tag for row in result]
