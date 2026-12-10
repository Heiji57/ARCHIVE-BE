from dataclasses import replace
from datetime import datetime, timedelta, timezone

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
from app.todo.domain.repositories.repository import ITodoRepository

_log = structlog.get_logger(__name__)


class SyncCalendarEventsUseCase:
    """사용자 캘린더 이벤트를 Google 과 동기화 (증분 우선).

    - 미연결 → None.
    - needs_reauth → 토큰 무효 상태이므로 sync 스킵하고 connection 그대로 반환 (FE 재연결 유도).
    - last_synced_at 이 staleness 이내면 스킵 (force=True 면 무시).
    - access_token 만료 시 refresh_token 으로 갱신. 갱신 실패 → needs_reauth 마킹.
    - syncToken 만료(410) → full resync (기존 이벤트 삭제 후 윈도우 재조회).
    - Google API 일시 장애 → 저장된 이벤트 유지하고 조용히 반환 (연결 보존).

    Google 원본 이벤트(ARCHIVE 가 push 하지 않은, archive_todo_id 없는 이벤트)는
    read-only CalendarEvent 가 아니라 **수정 가능한 Todo 로 승격**한다(google_event_id
    로 dedup). cancelled 된 이벤트는 연동된 todo 가 있으면 `calendar_auto_delete_todo`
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
    ) -> None:
        self._connection_repo = connection_repo
        self._event_repo = event_repo
        self._api_client = api_client
        self._config = config
        self._todo_repo = todo_repo
        self._settings_repo = settings_repo
        self._trash_notice = trash_notice

    async def execute(
        self, user_id: str, force: bool = False
    ) -> GoogleCalendarConnection | None:
        conn = await self._connection_repo.find_by_user_id(user_id)
        if conn is None:
            return None
        if conn.needs_reauth:
            return conn

        now = datetime.now(timezone.utc)

        if not force and conn.last_synced_at is not None:
            age = (now - conn.last_synced_at).total_seconds()
            if age < self._config.calendar_sync_staleness_seconds:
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
        auto_delete: bool | None = None  # cancelled 이벤트 등장 시에만 lazy 조회
        trashed = 0

        # 이벤트별 개별 조회(N+1) 대신, 조회가 필요한 이벤트(cancelled 또는 Google 원본)의
        # google_event_id 를 모아 1회 batch 조회 후 in-memory dict 로 참조한다.
        lookup_ids = [
            raw.google_event_id
            for raw in page.events
            if raw.status == "cancelled" or raw.archive_todo_id is None
        ]
        existing_todos = await self._todo_repo.find_by_google_event_ids(user_id, lookup_ids)
        todo_by_event_id = {t.google_event_id: t for t in existing_todos}

        for raw in page.events:
            if raw.status == "cancelled":
                cancelled_ids.append(raw.google_event_id)
                linked = todo_by_event_id.get(raw.google_event_id)
                if linked is not None:
                    if auto_delete is None:
                        user_settings = await self._settings_repo.find_by_user_id(user_id)
                        auto_delete = bool(
                            user_settings and user_settings.calendar_auto_delete_todo
                        )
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
            elif raw.archive_todo_id is not None:
                # ARCHIVE 가 push 한 이벤트 — read-model 에 mirror 하지 않는다(순환 방지).
                # todo 자체가 원본이므로 calendar_events 로 되돌려 받을 필요 없음.
                continue
            else:
                # Google 에서 직접 만든 이벤트 — 읽기전용 CalendarEvent 대신 수정 가능한
                # Todo 로 승격(google_event_id 로 dedup). 이미 승격돼 있으면 ARCHIVE 가
                # source of truth 이므로 Google 쪽 변경은 조용히 무시한다.
                existing_todo = todo_by_event_id.get(raw.google_event_id)
                if existing_todo is not None and existing_todo.external_origin is None:
                    # 마이그레이션 050 전에 가져온 할 일 — 같은 일정이 다시 오면 출처만 채운다
                    # (AI 가 초대 일정을 외부 데이터로 구분하게). 다른 내용은 그대로 둔다.
                    await self._todo_repo.set_external_origin(
                        existing_todo.id,
                        user_id,
                        "google" if raw.organizer_self else "google_invite",
                    )
                if existing_todo is None:
                    todo = Todo(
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
                        external_origin="google" if raw.organizer_self else "google_invite",
                    )
                    await self._todo_repo.create_from_calendar_event(todo)

        await self._event_repo.delete_by_google_ids(user_id, cancelled_ids)
        if trashed and self._trash_notice is not None:
            await self._trash_notice.todos_trashed(user_id, trashed)

        conn.sync_token = page.next_sync_token or conn.sync_token
        conn.last_synced_at = now
        conn.updated_at = now
        await self._connection_repo.save(conn)
        return conn

    async def _fetch(
        self, conn: GoogleCalendarConnection, now: datetime
    ) -> CalendarEventsPage:
        if conn.sync_token:
            return await self._api_client.list_events(
                conn.access_token, sync_token=conn.sync_token
            )
        time_min = (
            now - timedelta(days=self._config.calendar_initial_window_days)
        ).isoformat()
        time_max = (
            now + timedelta(days=self._config.calendar_future_window_days)
        ).isoformat()
        return await self._api_client.list_events(
            conn.access_token, time_min=time_min, time_max=time_max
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
