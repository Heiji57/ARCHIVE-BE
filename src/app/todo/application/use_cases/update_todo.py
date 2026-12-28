from dataclasses import dataclass, replace
from datetime import datetime, timezone

from fastapi.exceptions import RequestValidationError

from app.calendars.domain.repositories.repository import ICalendarRepository
from app.shared.domain.utils.id import generate_id
from app.todo.application.dtos.commands import UNSET, UpdateTodoCommand
from app.todo.application.services.calendar_guard import check_calendar_owned
from app.todo.domain.exceptions.exceptions import TodoNotFoundException
from app.todo.domain.models.todo import Todo
from app.todo.domain.models.value_objects import TaskStatus
from app.todo.domain.repositories.repository import ITodoRepository
from app.todo.domain.utils.recurrence import (
    compute_instance_due,
    compute_instance_end,
    compute_instance_start,
    generate_slots_from,
    is_virtual_id,
    make_virtual,
    parse_virtual_id,
)


def _is_pushable_series(master: Todo) -> bool:
    """master 가 GCal 에 push 된(연동 유지 중) 반복 시리즈인지 — 예외 row 를
    instance PATCH 로 반영할 수 있는 조건. gid 가 아직 없으면(master push 대기)
    instance ID 를 만들 수 없어 제외한다."""
    return (
        master.calendar_push_status is not None
        and master.push_intent != "delete"
        and master.google_event_id is not None
    )


@dataclass(frozen=True)
class UpdateTodoOutcome:
    """수정 결과 + 라우터가 추가로 enqueue 해야 할 캘린더 push 신호.

    todo: 응답으로 내려갈 엔티티 (기존 execute() 반환값과 동일).
    extra_push_todo_id: `todo`와 별개로 재푸시가 필요한 todo id — "following" 분리 시
    옛 base(master)의 until 이 truncate 되어 GCal-linked 라면, 응답은 새로 분리된
    base(todo)로 나가지만 재푸시는 옛 master 쪽에 필요하다.
    """
    todo: Todo
    extra_push_todo_id: str | None = None
    # 한 회차·한 할 일을 고쳤을 때 고치기 전 값(가상 회차면 그 회차의 투영). 시리즈 전체·
    # 이후 전체 수정은 None — 행동 학습(AI)이 "한 일을 옮김/끝냄" 만 기록하게 한다.
    before: Todo | None = None


class UpdateTodoUseCase:
    def __init__(
        self, todo_repo: ITodoRepository, calendar_repo: ICalendarRepository | None = None
    ) -> None:
        self._todo_repo = todo_repo
        self._calendar_repo = calendar_repo

    async def execute(self, cmd: UpdateTodoCommand) -> UpdateTodoOutcome:
        if isinstance(cmd.calendar_id, str):
            await check_calendar_owned(self._calendar_repo, cmd.user_id, cmd.calendar_id)
        if is_virtual_id(cmd.id):
            return await self._update_virtual(cmd)
        todo = await self._todo_repo.find_by_id(cmd.id, cmd.user_id)
        if not todo:
            raise TodoNotFoundException()
        if todo.is_series_base:
            return UpdateTodoOutcome(todo=await self._update_base(todo, cmd))
        if todo.series_id and cmd.recurrence_scope in ("following", "all"):
            master = await self._todo_repo.find_series_base(todo.series_id, cmd.user_id)
            if master:
                if cmd.recurrence_scope == "following":
                    return await self._update_following(
                        master, todo.original_date_key or todo.date_key, cmd, source=todo
                    )
                else:  # "all" — master 를 직접 업데이트해 전체 시리즈에 반영
                    saved = await self._update_base(master, cmd)
                    await self._todo_repo.delete_all_exceptions(master.id, cmd.user_id)
                    return UpdateTodoOutcome(todo=saved)
        # 일반 exception row 또는 일반 todo
        before = replace(todo, tags=list(todo.tags))
        return UpdateTodoOutcome(todo=await self._update_real(todo, cmd), before=before)

    # ── 가상 인스턴스 (DB 미저장) → 실체화 후 수정 ─────────────────────────────

    async def _update_virtual(self, cmd: UpdateTodoCommand) -> UpdateTodoOutcome:
        base_id, slot_date = parse_virtual_id(cmd.id)
        master = await self._todo_repo.find_series_base(base_id, cmd.user_id)
        if not master:
            raise TodoNotFoundException()

        scope = cmd.recurrence_scope
        if scope == "all":
            saved = await self._update_base(master, cmd)
            await self._todo_repo.delete_all_exceptions(master.id, cmd.user_id)
            return UpdateTodoOutcome(todo=saved)
        if scope == "following":
            return await self._update_following(master, slot_date, cmd)
        # "this" — exception row 생성/수정
        return UpdateTodoOutcome(
            todo=await self._materialize_and_update(master, slot_date, cmd),
            before=make_virtual(master, slot_date),
        )

    async def _materialize_and_update(
        self, master: Todo, slot_date: str, cmd: UpdateTodoCommand
    ) -> Todo:
        """가상 슬롯 → exception row 생성 후 패치 적용."""
        now = datetime.now(timezone.utc)
        inst_start = compute_instance_start(master.start_time, master.date_key, slot_date)
        inst_end = compute_instance_end(master.end_time, master.date_key, slot_date)
        exc = Todo(
            id=generate_id("todo"),
            user_id=master.user_id,
            title=master.title,
            status=master.status,
            date_key=slot_date,
            description=master.description,
            start_time=inst_start,
            end_time=inst_end,
            timezone=master.timezone,
            created_at=now,
            updated_at=now,
            recurrence_rule=None,
            series_id=master.id,
            original_date_key=slot_date,
            original_start_time=inst_start,
            master_google_event_id=master.google_event_id,
            tags=master.tags,
            due_date_key=compute_instance_due(master.due_date_key, master.date_key, slot_date),
            calendar_id=master.calendar_id,
            external_origin=master.external_origin,
        )
        self._apply_patch(exc, cmd)
        saved = await self._todo_repo.upsert_exception(exc)
        if _is_pushable_series(master):
            await self._mark_pushed(saved, cmd.user_id)
        return saved

    # ── "following" scope — 시리즈 분리 ────────────────────────────────────────

    async def _update_following(
        self,
        master: Todo,
        from_slot: str,
        cmd: UpdateTodoCommand,
        source: Todo | None = None,
    ) -> UpdateTodoOutcome:
        """from_slot 이후를 새 시리즈로 분리.

        1. 기존 base 의 until 을 from_slot 전날로 설정.
        2. 기존 exception row 중 from_slot 이후 것은 새 base 로 이전.
        3. 새 base 생성 후 패치 적용.

        source: 새 base 의 콘텐츠(title/description/status/timezone/tags/start_time/
        end_time) baseline. 가상 인스턴스에서 분리할 땐 None → master 를 그대로 투영한다
        (compute_instance_start/end 로 슬롯에 맞게 시간 보정). 이미 실체화된 예외 row 에서
        분리할 땐 그 row 자신을 넘긴다 — master 대신 써야 그 회차가 이미 갖고 있던
        개별 수정 내용(예: 이전에 "this" 스코프로 바꾼 시간)을 분리 과정에서 잃지 않는다.
        """
        from datetime import date, timedelta

        from app.todo.domain.models.todo import RecurrenceRule

        # 첫 회차부터의 분리는 시리즈 전체 수정과 같다 — 새 base 를 만들면 옛 base 가
        # 회차 0개(until < date_key)로 남는데, 이는 Google 의 RRULE 로 표현할 수 없어
        # (UNTIL < DTSTART) 옛 GCal 이벤트가 영원히 반복되며 중복 일정을 만든다.
        # 삭제 경로(_delete_following)와 같은 가드.
        if from_slot <= master.date_key:
            saved = await self._update_base(master, cmd)
            await self._todo_repo.delete_all_exceptions(master.id, cmd.user_id)
            return UpdateTodoOutcome(todo=saved)

        prev_date = (date.fromisoformat(from_slot) - timedelta(days=1)).isoformat()

        # 기존 base until 을 truncate
        old_rule = master.recurrence_rule
        if old_rule:
            new_until = prev_date if (old_rule.until is None or old_rule.until > prev_date) else old_rule.until
            # replace — weekdays/month_week 등 나머지 필드는 그대로 보존한다.
            master.recurrence_rule = replace(old_rule, until=new_until)
        await self._todo_repo.save(master)

        # GCal-linked 시리즈라면 단축된 RRULE(UNTIL) 을 옛 base 에 반영하도록 재푸시 예약.
        # 응답은 새로 분리된 base 로 나가므로(아래 new_base), 옛 master 의 push 는
        # extra_push_todo_id 로 별도 신호해 라우터가 즉시 enqueue 하게 한다.
        extra_push_todo_id: str | None = None
        if master.calendar_push_status is not None and master.push_intent != "delete":
            await self._todo_repo.mark_for_push(master.id, master.user_id)
            extra_push_todo_id = master.id

        # from_slot 이후 exception row 삭제 (source 가 그중 하나였다면 함께 삭제됨) — 새 base 로 재생성
        await self._todo_repo.delete_exceptions_from(master.id, master.user_id, from_slot)

        # 새 base 생성
        now = datetime.now(timezone.utc)
        if source is not None:
            new_start, new_end = source.start_time, source.end_time
        else:
            new_start = compute_instance_start(master.start_time, master.date_key, from_slot)
            new_end = compute_instance_end(master.end_time, master.date_key, from_slot)
        field_source = source or master
        # 예전에 실체화된 예외 row 는 base 마감을 그대로 복사해 할 날짜보다 앞설 수 있다
        # — 그 간격을 새 시리즈로 번지게 하지 않고 master 의 간격을 쓴다.
        due_source = field_source
        if due_source.due_date_key and due_source.due_date_key < due_source.date_key:
            due_source = master
        # 새 시리즈는 기존 규칙을 (종료일 없이) 그대로 이어받는다 — 위에서 until 만 잘린
        # master.recurrence_rule 기준. 규칙이 없는 비정상 master 면 매일 반복으로 폴백.
        new_rule = (
            replace(master.recurrence_rule, until=None)
            if master.recurrence_rule
            else RecurrenceRule(unit="day", interval=1)
        )
        if cmd.recurrence_rule:
            new_rule = cmd.recurrence_rule

        new_base = Todo(
            id=generate_id("todo"),
            user_id=master.user_id,
            title=field_source.title,
            status=TaskStatus.NOT_START,
            date_key=from_slot,
            description=field_source.description,
            start_time=new_start,
            end_time=new_end,
            timezone=field_source.timezone,
            created_at=now,
            updated_at=now,
            recurrence_rule=new_rule,
            tags=field_source.tags,
            due_date_key=compute_instance_due(
                due_source.due_date_key, due_source.date_key, from_slot
            ),
            calendar_id=field_source.calendar_id,
            external_origin=field_source.external_origin or master.external_origin,
        )
        self._apply_patch(new_base, cmd)
        # source 가 다른 날로 옮겨 둔 예외 row 면 시간이 from_slot 과 어긋난다
        # — base 불변식(start_time 로컬 날짜 == date_key)으로 맞춘다.
        new_base.anchor_time_to_date()
        saved = await self._todo_repo.save(new_base)
        return UpdateTodoOutcome(todo=saved, extra_push_todo_id=extra_push_todo_id)

    # ── base event 수정 ─────────────────────────────────────────────────────────

    async def _update_base(self, todo: Todo, cmd: UpdateTodoCommand) -> Todo:
        if cmd.recurrence_rule is not None:
            todo.recurrence_rule = cmd.recurrence_rule
        self._apply_patch(todo, cmd)
        re_push = todo.calendar_push_status is not None and todo.push_intent != "delete"
        saved = await self._todo_repo.save(todo)
        if re_push:
            await self._todo_repo.mark_for_push(saved.id, cmd.user_id)
            saved.calendar_push_status = "pending"
            saved.push_intent = "push"
        return saved

    # ── 실제 DB row (exception 또는 일반 todo) 수정 ─────────────────────────────

    async def _update_real(self, todo: Todo, cmd: UpdateTodoCommand) -> Todo:
        # 일반 todo(series_id 없음)에 recurrence_rule 이 오면 반복 시리즈 base 로 전환한다
        # (is_series_base = recurrence_rule 존재 AND series_id 없음 → 자동 충족).
        # 이미 다른 시리즈의 예외 row(series_id 있음)는 대상에서 제외 — 그 경우는
        # 가상 인스턴스의 "following" 분리 흐름(_update_following)을 써야 한다.
        if cmd.recurrence_rule is not None and todo.series_id is None:
            todo.recurrence_rule = cmd.recurrence_rule
        self._apply_patch(todo, cmd)
        if todo.series_id is not None:
            re_push = await self._refresh_exception_link(todo, todo.series_id, cmd.user_id)
        else:
            re_push = todo.calendar_push_status is not None and todo.push_intent != "delete"
        saved = await self._todo_repo.save(todo)
        if re_push:
            await self._mark_pushed(saved, cmd.user_id)
        return saved

    async def _refresh_exception_link(self, exc: Todo, series_id: str, user_id: str) -> bool:
        """예외 row 의 push 여부 판단 + master_google_event_id 스냅샷 갱신.

        예외 row 자체의 calendar_push_status 가 아니라 master(시리즈) 연동 상태를 본다 —
        "this" 로 실체화된 row 는 push 상태가 NULL 로 시작하기 때문. 스냅샷은 예외 row
        생성 뒤 master 가 push 됐을 수 있어(NULL 스냅샷) master 의 현재 gid 로 맞춘다.
        스냅샷이 NULL 이면 워커가 instance PATCH 대신 별도 이벤트를 만들어 중복된다.
        """
        master = await self._todo_repo.find_series_base(series_id, user_id)
        if master is None or not _is_pushable_series(master):
            return False
        exc.master_google_event_id = master.google_event_id
        return True

    async def _mark_pushed(self, saved: Todo, user_id: str) -> None:
        await self._todo_repo.mark_for_push(saved.id, user_id)
        saved.calendar_push_status = "pending"
        saved.push_intent = "push"

    # ── 공통 패치 헬퍼 ─────────────────────────────────────────────────────────

    def _apply_patch(self, todo: Todo, cmd: UpdateTodoCommand) -> None:
        if cmd.title is not None:
            todo.title = cmd.title
        if cmd.description is not None:
            todo.description = cmd.description
        # timezone 을 date_key 보다 먼저 — move_to 가 새 tz 의 벽시계 기준으로 시간을 옮기도록.
        if cmd.timezone is not UNSET:
            todo.timezone = cmd.timezone  # type: ignore[assignment]
        if cmd.date_key is not None:
            todo.move_to(cmd.date_key)
        if cmd.status is not None:
            new_status = TaskStatus(cmd.status)
            if new_status == TaskStatus.DONE:
                todo.complete()
            elif new_status == TaskStatus.IN_PROGRESS:
                todo.start()
            else:
                todo.status = TaskStatus.NOT_START
                todo.completed_at = None
        if cmd.start_time is not UNSET:
            todo.start_time = cmd.start_time  # type: ignore[assignment]
        if cmd.end_time is not UNSET:
            todo.end_time = cmd.end_time  # type: ignore[assignment]
        # 시간(또는 tz 만 바뀌어 로컬 날짜)이 자정을 넘기면 date_key 도 맞춘다. 시리즈 base
        # 는 제외 — base 의 date_key 는 시리즈 시작일이라 옮기면 모든 슬롯 계산이 바뀐다.
        time_changed = (
            cmd.start_time is not UNSET or cmd.end_time is not UNSET or cmd.timezone is not UNSET
        )
        if cmd.date_key is None and time_changed and not todo.is_series_base:
            todo.align_date_to_time()
        # base 는 반대로 시간을 date_key 에 맞춘다 — start_time 로컬 날짜(Google DTSTART)와
        # date_key(슬롯 기준)가 어긋나면 BYDAY RRULE 이 Google 에서 하루 밀린다. 규칙만
        # 바뀌는 경우도 포함(예전에 어긋난 채 저장된 base 가 요일 기반 규칙으로 바뀔 때).
        if todo.is_series_base and (time_changed or cmd.recurrence_rule is not None):
            todo.anchor_time_to_date()
        if cmd.tags is not UNSET:
            todo.tags = cmd.tags  # type: ignore[assignment]
        if cmd.calendar_id is not UNSET:
            todo.calendar_id = cmd.calendar_id  # type: ignore[assignment]
        if cmd.due_date_key is not UNSET:
            if cmd.due_date_key is not None and cmd.due_date_key < todo.date_key:
                raise RequestValidationError(
                    errors=[{
                        "type": "value_error",
                        "loc": ("body", "due_date_key"),
                        "msg": "due_date_key must be >= date_key",
                        "input": cmd.due_date_key,
                        "ctx": {"error": "due_date_key must be >= date_key"},
                    }]
                )
            todo.due_date_key = cmd.due_date_key  # type: ignore[assignment]
