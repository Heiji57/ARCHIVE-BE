from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from app.todo.domain.models.todo import Todo, TodoMeta
from app.todo.domain.models.user_tag import UserTag


@dataclass(frozen=True)
class WeeklyTrendDay:
    date_key: str
    done_count: int


@dataclass(frozen=True)
class TagCount:
    tag: str
    count: int


@dataclass(frozen=True)
class TodoStatsRaw:
    total: int
    done_count: int
    in_progress_count: int
    not_start_count: int
    weekly_trend: list[WeeklyTrendDay]
    tag_distribution: list[TagCount]


class ITodoRepository(ABC):
    @abstractmethod
    async def save(self, todo: Todo) -> Todo: ...

    @abstractmethod
    async def find_by_id(self, id: str, user_id: str) -> Todo | None: ...

    @abstractmethod
    async def find_meta_by_ids(self, user_id: str, ids: list[str]) -> list[TodoMeta]:
        """find_by_id 의 batch 버전 — 토픽 매칭 결과(todo_id 목록)를 1회 IN 조회로 실체화.

        반복 규칙·캘린더 push 상태 등 호출자(주제 매칭)가 읽지 않는 컬럼은 싣지 않는다.
        """
        ...

    @abstractmethod
    async def find_by_date_key(self, user_id: str, date_key: str) -> list[Todo]: ...

    @abstractmethod
    async def find_by_date_range(
        self, user_id: str, from_date: str, to_date: str
    ) -> list[Todo]: ...

    @abstractmethod
    async def tag_counts(self, user_id: str) -> dict[str, int]:
        """태그 → 그 태그가 붙은 할 일 수(실제 row 기준, 취소 회차 제외)."""
        ...

    @abstractmethod
    async def replace_tag(self, user_id: str, old: str, new: str | None) -> list[str]:
        """모든 할 일의 tags 에서 old 를 new 로 바꾸거나(None 이면 뺀다). 이미 new 가 있으면
        합친다(중복 없음, 순서 유지). 바뀐 할 일 id 목록 — 임베딩 갱신 대상."""
        ...

    @abstractmethod
    async def add_tag(
        self, user_id: str, name: str, todo_ids: list[str], max_tags: int
    ) -> list[str]:
        """todo_ids 중 이 태그가 없고 태그가 max_tags 개 미만인 할 일(휴지통 포함) 끝에 붙인다.
        바뀐 할 일 id 목록."""
        ...

    @abstractmethod
    async def count_open_due(self, user_id: str, today: str) -> tuple[int, int]:
        """(오늘 마감, 지난 마감) 개수 — 끝내지 않은 실제 row 만. 마감 알림용.

        오늘 마감 = due_date_key == today, 지난 마감 = coalesce(due_date_key, date_key) < today.
        """
        ...

    @abstractmethod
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
        """기간 밖 조회 — 실제 row(일반 todo + 예외 row)만. 시리즈 base 와 CANCELLED 제외.

        - overdue_before: 끝내지 않았고 마감(due_date_key, 없으면 date_key) < 이 날짜
        - due_from/due_to: due_date_key 가 그 기간(포함)
        - push_status: calendar_push_status 일치
        - calendar_ids: 그 캘린더들만(include_default_calendar 면 calendar_id IS NULL 인
          기본 캘린더 할 일도)
        정렬: 마감(없으면 date_key) 오래된 순.
        """
        ...

    @abstractmethod
    async def find_by_full_text(
        self, user_id: str, query: str, page: int, size: int
    ) -> tuple[list[Todo], int]: ...

    @abstractmethod
    async def delete(self, id: str, user_id: str) -> None: ...

    # ── 휴지통 (soft delete) ──
    @abstractmethod
    async def soft_delete(self, id: str, user_id: str, *, with_series: bool = False) -> None:
        """휴지통으로. with_series 면 시리즈 base 와 예외 row 를 함께."""
        ...

    @abstractmethod
    async def list_trashed(self, user_id: str) -> list[Todo]:
        """휴지통의 할 일(일반 + 시리즈 base, 최근 지운 순)."""
        ...

    @abstractmethod
    async def find_trashed(self, id: str, user_id: str) -> Todo | None: ...

    @abstractmethod
    async def restore(self, id: str, user_id: str, *, keep_link: bool = False) -> None:
        """시리즈면 예외 row 까지. Google 연동 흔적은 비운다(지울 때 Google 일정을 지웠으므로).

        `keep_link`: Google 일정이 아직 그대로다 — 연결을 두고, 앱에서 만든 할 일은 지우기 전에
        못 보낸 수정이 있을 수 있어 다시 보내기 대기로, 가져온 일정은 그대로 '연동됨' 으로 둔다
        (다시 보내면 Google 에만 있는 참석자·장소를 덮어쓴다). 지울 때 연동 중이던 행만."""
        ...

    @abstractmethod
    async def purge(self, id: str, user_id: str) -> list[str]:
        """영구 삭제 — 지운 row id(시리즈면 예외 row 까지). 일반 할 일·시리즈 base id 만 받는다."""
        ...

    @abstractmethod
    async def purge_trashed(self, user_id: str | None, before: datetime | None) -> list[str]:
        """휴지통 비우기 — user_id 없으면 모든 사용자, before 있으면 그보다 먼저 지운 것만.
        지운 row id 를 돌려준다(임베딩 정리용)."""
        ...

    @abstractmethod
    async def find_by_google_event_id(
        self, user_id: str, google_event_id: str
    ) -> Todo | None:
        """google_event_id 로 연동된 todo 조회 — Google 원본 이벤트 승격 시 dedup,
        cancelled 이벤트 처리 시 연동 todo 식별에 사용."""
        ...

    @abstractmethod
    async def find_by_google_event_ids(
        self, user_id: str, google_event_ids: list[str]
    ) -> list[Todo]:
        """find_by_google_event_id 의 batch 버전 — 캘린더 동기화 시 이벤트별 개별
        조회(N+1) 대신 1회 IN 조회로 처리하기 위해 사용."""
        ...

    @abstractmethod
    async def find_owned_ids(self, user_id: str, todo_ids: list[str]) -> set[str]:
        """todo_ids 중 이 사용자의 할 일로 있는 id — 휴지통에 있는 것도 포함.
        캘린더 동기화가 Google 일정의 archiveTodoId 표시가 이 사용자 것인지 볼 때 쓴다."""
        ...

    @abstractmethod
    async def create_from_calendar_event(self, todo: Todo) -> Todo | None:
        """Google Calendar 원본 이벤트를 Todo 로 최초 승격 — content + push 제어
        컬럼(calendar_push_status/google_event_id 등)을 한 번에 INSERT 한다.
        save()/merge() 는 push 컬럼을 의도적으로 건드리지 않으므로 이 전용 경로가 필요.
        반복 원본은 시리즈 base(recurrence_rule), 수정·취소된 회차는 예외 행(series_id·
        original_date_key·original_start_time·master_google_event_id)으로 넣는다.
        같은 (user_id, google_event_id) 나 같은 회차(series_id, original_date_key)가 이미
        있으면(동시 sync race·이미 고친 회차) None — 유니크 인덱스 + ON CONFLICT DO NOTHING."""
        ...

    @abstractmethod
    async def set_external_origin(self, todo_id: str, user_id: str, origin: str) -> None:
        """출처(external_origin)가 비어 있을 때만 채운다 — 있는 값을 바꾸거나 지우지 않는다.
        예외(신뢰를 낮추는 쪽으로만): google → ai_commit·ai_tainted, ai_commit → ai_tainted."""
        ...

    @abstractmethod
    async def clear_calendar_link(self, todo_id: str, user_id: str) -> None:
        """Google 쪽에서 이벤트가 사라졌을 때(cancelled) 단건 연동 흔적만 제거.
        bulk_clear_calendar_push(사용자 전체, 연결 해제 시)와 달리 todo 자체는 유지하고
        이 todo 하나만 unlink — 재push 시도 없음."""
        ...

    # ── Google Calendar push 상태 관리 (타겟 SQL 전용) ──────────────────────────
    # 아래 메서드들은 push 제어 컬럼(calendar_push_status/push_intent/push_started_at/
    # sync_attempt_id/push_retry_count/google_event_id)을 콘텐츠 save(merge)와 분리해
    # 관리한다. 워커 push 진행 상태와 사용자 편집 사이의 lost-update/clobber 방지.

    @abstractmethod
    async def mark_for_push(self, todo_id: str, user_id: str) -> None:
        """사용자 행동으로 콘텐츠 push 예약 — status='pending', intent='push',
        retry_count=0, sync_attempt_id/push_started_at=NULL. google_event_id 는 보존
        (기존 이벤트가 있으면 update, 없으면 create)."""
        ...

    @abstractmethod
    async def relink_series_exceptions(
        self, series_id: str, user_id: str, master_google_event_id: str
    ) -> list[Todo]:
        """시리즈 base 가 새 Google 일정으로 연동됐을 때(되살린 뒤 첫 push 등) 예외 row 를 잇는다.

        모든 예외 row 의 `master_google_event_id` 스냅샷을 새 gid 로 맞추고, 취소 아닌 row 는
        push 대기(instance PATCH)로 둔다. 취소 row 는 push 상태를 건드리지 않는다 — 호출자가
        그 회차 instance 를 지운다. 갱신된 예외 row 전부를 돌려준다(지운 row 제외)."""
        ...

    @abstractmethod
    async def mark_for_delete(self, todo_id: str, user_id: str) -> None:
        """연동 해제 예약 — status='pending_delete', intent='delete', retry_count=0,
        sync_attempt_id/push_started_at=NULL. google_event_id 보존(삭제 대상 식별용)."""
        ...

    @abstractmethod
    async def claim_pending_pushes(
        self,
        user_id: str,
        attempt_id: str,
        max_retries: int,
        stuck_before: datetime,
        batch_size: int,
    ) -> list[Todo]:
        """배치 claim — 처리 대상 todo 를 원자적으로 'syncing' 마킹하고 반환.

        SKIP LOCKED 로 동시 워커의 중복 claim 방지. staleness 게이트는 'syncing'
        상태에만 적용(stuck 워커 재claim). 반환된 각 Todo 는 push_intent /
        google_event_id(=claim 시점 스냅샷) / sync_attempt_id(=attempt_id) 를 싣는다."""
        ...

    @abstractmethod
    async def claim_single_pending_push(
        self, todo_id: str, user_id: str, attempt_id: str
    ) -> Todo | None:
        """즉시 단건 claim — pending / pending_delete 상태의 특정 todo 를 'syncing'
        마킹하고 반환. 이미 배치가 가져갔거나(다른 상태) 없으면 None."""
        ...

    @abstractmethod
    async def heartbeat_push(self, todo_id: str, user_id: str, attempt_id: str) -> bool:
        """처리 직전 push_started_at 갱신(소유권 유지 확인). attempt_id 불일치(재claim
        당함)면 False → 호출자는 이 항목 처리를 건너뛴다."""
        ...

    @abstractmethod
    async def finalize_push_success(
        self, todo_id: str, user_id: str, attempt_id: str, google_event_id: str
    ) -> bool:
        """콘텐츠 push 성공 반영 — status='synced', google_event_id 세팅, 나머지 정리.
        attempt_id 가드. affected=0(재claim/사용자 편집으로 상태 변경)이면 False."""
        ...

    @abstractmethod
    async def is_linked_to(self, todo_id: str, user_id: str, google_event_id: str) -> bool:
        """할 일(휴지통 포함)이 지금 이 일정에 이어져 있는지 — 다른 push 의 확정과 겹치지 않게
        행을 잠그고 본다."""
        ...

    @abstractmethod
    async def finalize_delete_success(
        self, todo_id: str, user_id: str, attempt_id: str
    ) -> bool:
        """연동 해제 성공 반영 — 모든 push 컬럼 NULL/0(완전 unlink). attempt_id 가드."""
        ...

    @abstractmethod
    async def finalize_push_failure(
        self, todo_id: str, user_id: str, attempt_id: str, retry_count: int
    ) -> bool:
        """push/delete 실패 반영 — status='failed', retry_count 증가. push_intent /
        google_event_id 는 보존(재시도 시 의도/대상 유지). attempt_id 가드."""
        ...

    @abstractmethod
    async def bulk_clear_calendar_push(self, user_id: str) -> None:
        """연결 해제 시 사용자의 모든 todo push 활성 상태 초기화.

        google_event_id 는 보존한다 — 재연결 시 find_by_google_event_id 의 dedup 키로
        재사용돼, 같은 Google 이벤트가 다음 full resync 에서 중복 todo 로 재생성되는
        것을 막는다(특히 Google 원본에서 승격된 todo — archiveTodoId 태그가 없어
        google_event_id 가 유일한 dedup 수단). calendar_push_status=NULL 이라 worker
        가 claim 대상(pending/pending_delete/failed/syncing)에서 제외해 안전하다."""
        ...

    @abstractmethod
    async def reset_failed_retry_counts(self, user_id: str) -> None:
        """재연결 시 failed 로 소진된 재시도 카운트 리셋 — 재연결만으로 재시도 재개."""
        ...

    # ── 반복 Todo 전용 ──────────────────────────────────────────────────────────

    @abstractmethod
    async def find_series_base(self, series_id: str, user_id: str) -> Todo | None:
        """series_id 로 base event 조회 (recurrence_rule IS NOT NULL, series_id IS NULL)."""
        ...

    @abstractmethod
    async def find_occurrences_by_date_range(
        self, user_id: str, from_date: str, to_date: str
    ) -> list[Todo]:
        """지금 날짜(date_key)가 기간 안인 반복 회차(exception row) — 옮겨 온 회차도 든다."""
        ...

    @abstractmethod
    async def find_masters_overlapping(
        self, user_id: str, from_date: str, to_date: str
    ) -> list[Todo]:
        """조회 범위와 겹치는 반복 시리즈 base event 목록.

        겹침 조건: base.date_key <= to_date AND (until IS NULL OR until >= from_date).
        """
        ...

    @abstractmethod
    async def find_exceptions_batch(
        self, user_id: str, series_ids: list[str], from_date: str, to_date: str
    ) -> list[Todo]:
        """복수 시리즈의 exception row 를 1회 IN 조회로 가져온다.

        original_date_key 가 [from_date, to_date] 에 속하는 행만 반환.
        """
        ...

    @abstractmethod
    async def find_all_exceptions(self, series_id: str, user_id: str) -> list[Todo]:
        """시리즈 전체 exception row 조회 (삭제·이동 시 사용)."""
        ...

    @abstractmethod
    async def upsert_exception(self, todo: Todo) -> Todo:
        """exception row INSERT or UPDATE.

        ON CONFLICT (series_id, original_date_key) WHERE series_id IS NOT NULL
        DO UPDATE SET ... — 동시 요청 레이스 방어.
        """
        ...

    @abstractmethod
    async def delete_exceptions_from(
        self, series_id: str, user_id: str, from_date: str
    ) -> None:
        """original_date_key >= from_date 인 exception row 삭제 ("이후 전체 삭제" 시)."""
        ...

    @abstractmethod
    async def delete_all_exceptions(self, series_id: str, user_id: str) -> None:
        """시리즈의 모든 exception row 삭제 ("전체 삭제" 시)."""
        ...

    @abstractmethod
    async def get_todo_stats(
        self,
        user_id: str,
        range_from: str,
        range_to: str,
        week_from: str,
        week_to: str,
        tz: str,
    ) -> TodoStatsRaw:
        """대시보드 통계 집계.

        range_from/to = 상태 카운트·tag 분포 집계 범위 (YYYY-MM-DD).
        week_from/to  = weekly_trend 슬롯 범위 (항상 이번 ISO 주).
        tz            = completed_at → 로컬 날짜 변환용 IANA timezone.
        """
        ...

    @abstractmethod
    async def search_tags(self, user_id: str, query: str, limit: int) -> list[str]:
        """태그 자동완성 검색 — 이 사용자의 전체 todo 이력(현재 로드 범위와 무관)에서
        접두(prefix) 매칭되는 태그명을 사용 빈도 내림차순(동률 시 가나다순)으로 반환.

        Postgres FTS(to_tsvector/to_tsquery, 'simple' config) 기반 prefix 매칭.
        query 정제 후 매칭 가능한 토큰이 하나도 없으면(특수문자만 입력 등) 빈 리스트.
        """
        ...


class IUserTagRepository(ABC):
    @abstractmethod
    async def list_by_user(self, user_id: str) -> list[UserTag]: ...

    @abstractmethod
    async def find_by_name(self, user_id: str, name: str) -> UserTag | None: ...

    @abstractmethod
    async def save(self, tag: UserTag) -> UserTag: ...

    @abstractmethod
    async def delete_by_name(self, user_id: str, name: str) -> None: ...
