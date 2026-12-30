from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog

from app.google_calendar.application.ports import TrashedTodosNotice
from app.google_calendar.application.services.token_manager import (
    ensure_valid_access_token,
)
from app.google_calendar.domain.exceptions.exceptions import (
    CalendarApiUnavailableException,
    CalendarReauthRequiredException,
)
from app.google_calendar.domain.models.calendar_connection import GoogleCalendarConnection
from app.google_calendar.domain.models.calendar_event import CalendarEvent
from app.google_calendar.domain.repositories.repository import (
    ICalendarEventRepository,
    IGoogleCalendarConnectionRepository,
)
from app.google_calendar.infrastructure.api.google_calendar_client import (
    CalendarEventsPage,
    CalendarSyncTokenExpiredError,
    GoogleCalendarApiClient,
    RawCalendarEvent,
)
from app.settings.domain.repositories.repository import IUserSettingsRepository
from app.shared.domain.utils.id import generate_id
from app.shared.infrastructure.config.oauth import GoogleCalendarConfig
from app.todo.domain.models.todo import Todo
from app.todo.domain.models.value_objects import TaskStatus
from app.todo.domain.repositories.calendar_delete_outbox import ICalendarDeleteOutboxRepository
from app.todo.domain.repositories.repository import ITodoRepository
from app.todo.domain.utils.recurrence import (
    compute_instance_due,
    compute_instance_start,
    rrule_to_rule,
)

_log = structlog.get_logger(__name__)


def _origin(raw: RawCalendarEvent) -> str:
    return "google" if raw.organizer_self else "google_invite"


def _zone(name: str | None) -> tzinfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _local_date(at: datetime | None, tz: tzinfo | None) -> str | None:
    """시각의 로컬 날짜(YYYY-MM-DD) — tz 가 없으면 Google 이 준 오프셋 그대로."""
    if at is None:
        return None
    return (at.astimezone(tz) if tz else at).date().isoformat()


class SyncCalendarEventsUseCase:
    """사용자 캘린더 이벤트를 Google 과 동기화 (증분 우선).

    - 미연결 → None.
    - needs_reauth → 토큰 무효 상태이므로 sync 스킵하고 connection 그대로 반환 (FE 재연결 유도).
    - last_synced_at 이 staleness 이내면 스킵 (force=True 면 무시).
    - access_token 만료 시 refresh_token 으로 갱신. 갱신 실패 → needs_reauth 마킹.
    - syncToken 만료(410) → full resync (기존 이벤트 삭제 후 윈도우 재조회).
    - Google API 일시 장애 → 저장된 이벤트 유지하고 조용히 반환 (연결 보존).

    Google 원본 이벤트(ARCHIVE 가 push 하지 않은 이벤트 — archiveTodoId 표시가 없거나, 있어도
    가리키는 할 일이 이 사용자에게 없는 것)는 read-only CalendarEvent 가 아니라 **수정 가능한
    Todo 로 승격**한다(google_event_id 로 dedup). 반복 원본은 ARCHIVE 규칙으로 옮길 수 있으면
    시리즈 base 로, 그 수정·취소 회차는 예외 row 로 — 옮길 수 없으면 기간 안 회차를 하나씩.
    cancelled 된 이벤트는 연동된 todo 가 있으면 `calendar_auto_delete_todo`
    설정에 따라 휴지통으로 보내거나 연동 해제한다. 휴지통으로 보낸 것은 동기화 한 번에 알림
    하나로 묶는다(`trash_notice`).
    """

    def __init__(
        self,
        connection_repo: IGoogleCalendarConnectionRepository,
        event_repo: ICalendarEventRepository,
        api_client: GoogleCalendarApiClient,
        config: GoogleCalendarConfig,
        todo_repo: ITodoRepository,
        settings_repo: IUserSettingsRepository,
        trash_notice: TrashedTodosNotice | None = None,
        calendar_deletes: ICalendarDeleteOutboxRepository | None = None,
    ) -> None:
        self._connection_repo = connection_repo
        self._event_repo = event_repo
        self._api_client = api_client
        self._config = config
        self._todo_repo = todo_repo
        self._settings_repo = settings_repo
        self._trash_notice = trash_notice
        self._calendar_deletes = calendar_deletes
        self._auto_delete: bool | None = None

    async def execute(
        self, user_id: str, force: bool = False
    ) -> GoogleCalendarConnection | None:
        conn = await self._connection_repo.find_by_user_id(user_id)
        if conn is None:
            return None
        if conn.needs_reauth:
            return conn

        now = datetime.now(timezone.utc)

        if not force and not conn.is_sync_stale(now, self._config.calendar_sync_staleness_seconds):
            return conn

        # ── 토큰 갱신 (pull-sync / push 공용 헬퍼) ──────────────────────────────
        try:
            access_token = await ensure_valid_access_token(
                conn, self._api_client, self._connection_repo, now
            )
        except CalendarApiUnavailableException:
            # 토큰 갱신 중 Google 일시 장애 — reauth 아님.
            # 이벤트 조회 장애와 동일하게 이번 사이클 skip.
            _log.warning("calendar.sync.token_refresh_unavailable", user_id=user_id)
            return conn
        if access_token is None:
            return conn  # needs_reauth — FE 재연결 유도

        # 앱에서 지웠지만 Google 에는 아직 있는 일정 — 휴지통까지 비웠으면 가리키는 할 일이 없어
        # Google 원본으로 보이므로 다시 가져오지 않게 뺀다. 조회 **전에** 읽는다 — 뒤에 읽으면
        # 그 사이 지워진 일정이 목록에는 있고 여기에는 없다.
        deleting = (
            await self._calendar_deletes.pending_event_ids(user_id)
            if self._calendar_deletes is not None
            else set()
        )
        deleting_todos = (
            await self._calendar_deletes.pending_todo_ids(user_id)
            if self._calendar_deletes is not None
            else set()
        )

        # ── 이벤트 조회 (증분 / full) ──────────────────────────────────────────
        try:
            page = await self._fetch(conn, now)
        except CalendarSyncTokenExpiredError:
            _log.info("calendar.sync.token_expired_full_resync", user_id=user_id)
            conn.sync_token = None
            await self._event_repo.delete_all_by_user(user_id)
            try:
                page = await self._fetch(conn, now)
            except CalendarApiUnavailableException:
                return conn
        except CalendarReauthRequiredException:
            conn.needs_reauth = True
            conn.updated_at = now
            await self._connection_repo.save(conn)
            return conn
        except CalendarApiUnavailableException:
            _log.warning("calendar.sync.api_unavailable", user_id=user_id)
            return conn

        # ── todo 승격 + cancelled 처리 ─────────────────────────────────────────
        # 레거시 calendar_events read-model 정리(하위호환) — 신규 이벤트는 더 이상
        # 이 테이블에 쌓이지 않고 전부 todo 로 승격되므로 cancelled_ids 정리만 유지.
        cancelled_ids: list[str] = []
        self._auto_delete = None  # 설정은 cancelled 이벤트 등장 시에만 lazy 조회
        trashed = 0

        # 반복 원본을 먼저 — 같은 페이지의 수정·취소 회차가 방금 만든 base 를 찾게.
        events = sorted(
            (
                raw
                for raw in page.events
                if raw.status == "cancelled"
                or not (
                    deleting & {raw.google_event_id, raw.recurring_event_id}
                    or raw.archive_todo_id in deleting_todos
                )
            ),
            key=lambda raw: raw.recurrence is None,
        )

        # archiveTodoId 표시는 **이 사용자의 할 일(휴지통 포함)이 있을 때만** "ARCHIVE 가 올린
        # 일정"으로 본다. 다른 ARCHIVE 환경(로컬 개발 등)이 같은 Google 계정에 올린 일정은
        # 표시가 남아 있어도 가리키는 할 일이 여기 없다 — Google 원본처럼 가져온다.
        archive_ids = [raw.archive_todo_id for raw in events if raw.archive_todo_id]
        owned_ids = (
            await self._todo_repo.find_owned_ids(user_id, archive_ids) if archive_ids else set()
        )

        def ours(raw: RawCalendarEvent) -> bool:
            return raw.archive_todo_id is not None and raw.archive_todo_id in owned_ids

        # 이벤트별 개별 조회(N+1) 대신, 조회가 필요한 이벤트(cancelled 또는 Google 원본)의
        # google_event_id 와 회차의 원본 id 를 모아 1회 batch 조회 후 in-memory dict 로 참조한다.
        lookup_ids = [
            raw.google_event_id for raw in events if raw.status == "cancelled" or not ours(raw)
        ] + [raw.recurring_event_id for raw in events if raw.recurring_event_id and not ours(raw)]
        existing_todos = await self._todo_repo.find_by_google_event_ids(user_id, lookup_ids)
        todo_by_event_id = {t.google_event_id: t for t in existing_todos}
        # 이번 동기화에서 가져온 반복 base — 그 회차의 예외(수정·취소)는 가져오기의 일부다.
        new_base_ids: set[str] = set()
        # 가져오려 했지만 이미 있는 원본(휴지통 행이 gid 를 차지 등) — 그 회차도 가져오지 않는다.
        skipped_masters: set[str] = set()

        for raw in events:
            if raw.status == "cancelled":
                cancelled_ids.append(raw.google_event_id)
                linked = todo_by_event_id.get(raw.google_event_id)
                if linked is not None:
                    auto_delete = await self._auto_delete_enabled(user_id)
                    if auto_delete and linked.series_id is not None:
                        # 반복의 한 회차(예외 row) — 휴지통이 아니라 "이 회차 삭제"와 같은 취소로.
                        # 휴지통에 넣으면 회차 유일 인덱스를 계속 차지해, 그 회차를 다시 고칠 때
                        # 휴지통 행에 덮어써져 사라진다(휴지통 목록에도 안 보인다).
                        await self._todo_repo.save(
                            replace(linked, status=TaskStatus.CANCELLED, updated_at=now)
                        )
                        await self._todo_repo.clear_calendar_link(linked.id, user_id)
                    elif auto_delete:
                        # 휴지통으로(30일 안에 되살릴 수 있다). 시리즈 base 면 예외 row 까지.
                        # Google 쪽 일정은 이미 없으니 gid 를 먼저 비운다 — 휴지통 행이 gid 유일
                        # 인덱스를 차지하면 Google 에서 일정을 되살렸을 때 다시 가져오기가
                        # ON CONFLICT DO NOTHING 으로 조용히 건너뛰어진다.
                        await self._todo_repo.clear_calendar_link(linked.id, user_id)
                        await self._todo_repo.soft_delete(
                            linked.id, user_id, with_series=linked.is_series_base
                        )
                        trashed += 1
                    else:
                        await self._todo_repo.clear_calendar_link(linked.id, user_id)
                elif raw.recurring_event_id and raw.recurring_event_id not in skipped_masters:
                    # 실체화되지 않은(가상) 회차가 Google 에서 취소됨 — 가져오는 중인 시리즈면
                    # 원본 모양 그대로, 이미 있던 시리즈면 자동 삭제 설정을 따라 그 회차를 취소.
                    base = todo_by_event_id.get(raw.recurring_event_id)
                    if base is not None and base.is_series_base and (
                        base.id in new_base_ids or await self._auto_delete_enabled(user_id)
                    ):
                        await self._import_occurrence(raw, base, now, cancelled=True)
            elif ours(raw):
                # ARCHIVE 가 push 한 이벤트 — read-model 에 mirror 하지 않는다(순환 방지).
                # todo 자체가 원본이므로 calendar_events 로 되돌려 받을 필요 없음.
                continue
            else:
                # Google 에서 직접 만든 이벤트(또는 다른 ARCHIVE 환경이 올린 일정) — 읽기전용
                # CalendarEvent 대신 수정 가능한 Todo 로 승격(google_event_id 로 dedup).
                # 이미 승격돼 있으면 ARCHIVE 가 source of truth 이므로 Google 쪽 변경은 조용히
                # 무시한다.
                existing_todo = todo_by_event_id.get(raw.google_event_id)
                if existing_todo is not None and existing_todo.external_origin is None:
                    # 마이그레이션 050 전에 가져온 할 일 — 같은 일정이 다시 오면 출처만 채운다
                    # (AI 가 초대 일정을 외부 데이터로 구분하게). 다른 내용은 그대로 둔다.
                    await self._todo_repo.set_external_origin(
                        existing_todo.id, user_id, _origin(raw)
                    )
                if existing_todo is not None or raw.recurring_event_id in skipped_masters:
                    continue
                if raw.recurrence:
                    base = await self._import_master(raw, user_id, access_token, now)
                    if base is not None:
                        todo_by_event_id[raw.google_event_id] = base
                        new_base_ids.add(base.id)
                    else:
                        skipped_masters.add(raw.google_event_id)
                    continue
                base = (
                    todo_by_event_id.get(raw.recurring_event_id)
                    if raw.recurring_event_id
                    else None
                )
                if base is not None and base.is_series_base:
                    # 반복의 수정된 회차 — 가져오는 중인 시리즈만(이미 있던 시리즈는 ARCHIVE 가
                    # 원본이라 Google 쪽 변경을 무시한다, 단일 일정과 같은 규칙).
                    if base.id in new_base_ids:
                        await self._import_occurrence(raw, base, now)
                    continue
                # 단일 일정 — 또는 ARCHIVE 규칙으로 옮길 수 없는 반복의 회차(하나씩 가져온다).
                await self._import_single(raw, user_id, now)

        await self._event_repo.delete_by_google_ids(user_id, cancelled_ids)
        if trashed and self._trash_notice is not None:
            await self._trash_notice.todos_trashed(user_id, trashed)

        conn.sync_token = page.next_sync_token or conn.sync_token
        conn.last_synced_at = now
        conn.updated_at = now
        await self._connection_repo.save(conn)
        return conn

    def _window(self, now: datetime) -> tuple[str, str]:
        time_min = now - timedelta(days=self._config.calendar_initial_window_days)
        time_max = now + timedelta(days=self._config.calendar_future_window_days)
        return time_min.isoformat(), time_max.isoformat()

    async def _fetch(
        self, conn: GoogleCalendarConnection, now: datetime
    ) -> CalendarEventsPage:
        if conn.sync_token:
            return await self._api_client.list_events(
                conn.access_token, sync_token=conn.sync_token
            )
        time_min, time_max = self._window(now)
        return await self._api_client.list_events(
            conn.access_token, time_min=time_min, time_max=time_max
        )

    async def _auto_delete_enabled(self, user_id: str) -> bool:
        if self._auto_delete is None:
            user_settings = await self._settings_repo.find_by_user_id(user_id)
            self._auto_delete = bool(user_settings and user_settings.calendar_auto_delete_todo)
        return self._auto_delete

    async def _import_single(self, raw: RawCalendarEvent, user_id: str, now: datetime) -> None:
        await self._todo_repo.create_from_calendar_event(
            Todo(
                id=generate_id("todo"),
                user_id=user_id,
                title=raw.title or "(제목 없음)",
                status=TaskStatus.NOT_START,
                date_key=raw.date_key,
                description=raw.description or "",
                start_time=raw.start_at,
                end_time=raw.end_at,
                timezone=raw.timezone,
                created_at=now,
                updated_at=now,
                google_event_id=raw.google_event_id,
                # 다른 사람이 만든 초대 일정은 AI 가 지시문 주입 가능성이 있는 데이터로 본다.
                external_origin=_origin(raw),
            )
        )

    async def _import_master(
        self, raw: RawCalendarEvent, user_id: str, access_token: str, now: datetime
    ) -> Todo | None:
        """Google 반복 원본 → ARCHIVE 시리즈 base. 규칙을 옮길 수 없으면 기간 안의 회차를
        하나씩 가져오고 None(base 없음)."""
        tz = _zone(raw.timezone)
        date_key = _local_date(raw.start_at, tz) or raw.date_key
        rule = rrule_to_rule(
            raw.recurrence or (), date_key, tz or (raw.start_at.tzinfo if raw.start_at else None)
        )
        if rule is None:
            time_min, time_max = self._window(now)
            instances = await self._api_client.list_instances(
                access_token, raw.google_event_id, time_min=time_min, time_max=time_max
            )
            known = {
                t.google_event_id
                for t in await self._todo_repo.find_by_google_event_ids(
                    user_id, [i.google_event_id for i in instances]
                )
            }
            for inst in instances:
                if inst.status != "cancelled" and inst.google_event_id not in known:
                    # 회차는 원본의 주최 정보를 물려받는다.
                    await self._import_single(
                        replace(inst, organizer_self=raw.organizer_self), user_id, now
                    )
            return None
        return await self._todo_repo.create_from_calendar_event(
            Todo(
                id=generate_id("todo"),
                user_id=user_id,
                title=raw.title or "(제목 없음)",
                status=TaskStatus.NOT_START,
                # 시리즈 base 불변식: 시간 있는 base 는 start_time 의 로컬 날짜 == date_key.
                date_key=date_key,
                description=raw.description or "",
                start_time=raw.start_at,
                end_time=raw.end_at,
                timezone=raw.timezone,
                created_at=now,
                updated_at=now,
                recurrence_rule=rule,
                google_event_id=raw.google_event_id,
                external_origin=_origin(raw),
            )
        )

    async def _import_occurrence(
        self, raw: RawCalendarEvent, base: Todo, now: datetime, *, cancelled: bool = False
    ) -> None:
        """반복의 수정·취소된 회차 → 예외 row. 그 회차에 예외 row 가 이미 있으면(ARCHIVE 에서
        고친 회차) 건드리지 않는다(ON CONFLICT DO NOTHING)."""
        tz = _zone(base.timezone) or _zone(raw.timezone)
        original_date_key = _local_date(raw.original_start_at, tz) or raw.original_date_key
        if not original_date_key:
            return
        if cancelled:
            # "이 회차 삭제"(delete_todo._cancel_slot)와 같은 모양.
            start_time = compute_instance_start(base.start_time, base.date_key, original_date_key)
            date_key, end_time, timezone_ = original_date_key, None, base.timezone
            title, description = base.title, base.description
        else:
            start_time, end_time = raw.start_at, raw.end_at
            date_key = _local_date(raw.start_at, tz) or raw.date_key
            timezone_ = raw.timezone or base.timezone
            title, description = raw.title or base.title, raw.description or ""
        await self._todo_repo.create_from_calendar_event(
            Todo(
                id=generate_id("todo"),
                user_id=base.user_id,
                title=title,
                status=TaskStatus.CANCELLED if cancelled else TaskStatus.NOT_START,
                date_key=date_key,
                description=description,
                start_time=start_time,
                end_time=end_time,
                timezone=timezone_,
                created_at=now,
                updated_at=now,
                series_id=base.id,
                original_date_key=original_date_key,
                original_start_time=raw.original_start_at,
                master_google_event_id=base.google_event_id,
                google_event_id=raw.google_event_id,
                tags=list(base.tags),
                due_date_key=compute_instance_due(base.due_date_key, base.date_key, date_key),
                calendar_id=base.calendar_id,
                external_origin=base.external_origin,  # 회차는 base 의 출처를 잇는다
            )
        )

    def _to_entity(
        self, raw: RawCalendarEvent, conn: GoogleCalendarConnection, now: datetime
    ) -> CalendarEvent:
        return CalendarEvent(
            id=generate_id("cevt"),
            user_id=conn.user_id,
            connection_id=conn.id,
            google_event_id=raw.google_event_id,
            calendar_id=raw.calendar_id,
            title=raw.title,
            description=raw.description,
            location=raw.location,
            start_at=raw.start_at,
            end_at=raw.end_at,
            all_day=raw.all_day,
            date_key=raw.date_key,
            timezone=raw.timezone,
            status=raw.status,
            html_link=raw.html_link,
            created_at=now,
            updated_at=now,
        )
