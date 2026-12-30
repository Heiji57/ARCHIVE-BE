from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.shared.domain.models.base import BaseEntity
from app.topic.domain.models.structured_digest import StructuredDigest
from app.topic.domain.models.value_objects import DigestStatus

# 이보다 오래 '정리 중' 이면 워커가 죽은 것으로 보고 다시 시작할 수 있게 한다. 재시도할 때마다
# 상태를 다시 쓰므로(updated_at) 살아 있는 작업은 한 번의 시도 시간만 넘지 않으면 된다.
DIGEST_STUCK_AFTER = timedelta(minutes=30)


@dataclass(kw_only=True)
class Topic(BaseEntity):
    user_id: str
    name: str  # max 100 chars
    description: str = ""  # max 500 chars


@dataclass(kw_only=True)
class TopicDigest(BaseEntity):
    topic_id: str
    user_id: str
    status: DigestStatus
    content: str | None = None
    watermark_date_key: str | None = None  # YYYY-MM-DD, last processed date
    # 증분 커서 — 날짜가 아니라 시각이어야 정리 당일 이후에 쓴 회고도 다음 증분에 잡힌다.
    last_generated_at: datetime | None = None
    incremental_count: int = 0
    full_fingerprint: str | None = None
    source_entry_ids: list[str] = field(default_factory=list)
    # 구조화 정리(큰 주제·날짜별 한 일·근거). 구조화 도입 전 정리는 None — 다시 정리하면 채워진다.
    structured: StructuredDigest | None = None

    def is_running(self, now: datetime) -> bool:
        return (
            self.status == DigestStatus.IN_PROGRESS
            and now - (self.updated_at or self.created_at) < DIGEST_STUCK_AFTER
        )


@dataclass(kw_only=True)
class EntryChunk(BaseEntity):
    entry_id: str
    user_id: str
    chunk_index: int
    text: str
    date_key: str  # YYYY-MM-DD (from entry), for watermark filtering
    embedding: list[float] | None = None


@dataclass(kw_only=True)
class TodoEmbedding(BaseEntity):
    todo_id: str
    user_id: str
    text: str  # title + description + tags
    date_key: str  # YYYY-MM-DD (todo's date_key), for watermark filtering
    status: str  # TaskStatus value, for filtering in_progress/done
    embedding: list[float] | None = None


@dataclass(kw_only=True)
class EmbeddingQueueItem(BaseEntity):
    entity_type: str  # 'entry' | 'todo'
    entity_id: str
    user_id: str


@dataclass(frozen=True, kw_only=True)
class SimilarChunk:
    """벡터 검색이 돌려주는 회고 청크 — 임베딩을 **뺀** 읽기 모델.

    검색 결과를 `EntryChunk` 로 돌려주면 embedding=None 을 채워 넣게 되는데, 그러면
    "값이 없다"와 "안 실어왔다"가 구분되지 않아 나중에 조용히 틀린다. 매칭·프롬프트
    조립 어느 쪽도 임베딩을 읽지 않으므로 아예 타입에서 지운다 (768 float × limit 만큼의
    전송·역직렬화도 함께 사라진다).
    """

    id: str
    entry_id: str
    chunk_index: int
    text: str
    date_key: str  # YYYY-MM-DD


@dataclass(frozen=True, kw_only=True)
class SimilarTodo:
    """벡터 검색이 돌려주는 할일 — 임베딩을 뺀 읽기 모델. SimilarChunk 와 같은 이유."""

    id: str
    todo_id: str
    text: str
    date_key: str  # YYYY-MM-DD
    status: str  # TaskStatus value
