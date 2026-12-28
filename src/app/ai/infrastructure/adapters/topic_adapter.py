"""AI 포트 → 주제와 주제 정리 읽기."""

from typing import Any

from app.topic.domain.repositories.repository import ITopicDigestRepository, ITopicRepository


class TopicAdapter:
    def __init__(self, topic_repo: ITopicRepository, digest_repo: ITopicDigestRepository) -> None:
        self._topics = topic_repo
        self._digests = digest_repo

    async def list_all(self, user_id: str) -> list[dict[str, Any]]:
        topics = await self._topics.find_all_by_user(user_id)
        digests = await self._digests.find_by_topics([t.id for t in topics], user_id)
        return [
            {
                "id": t.id,
                "name": t.name,
                "description": t.description,
                "has_digest": bool(t.id in digests and digests[t.id].content),
            }
            for t in topics
        ]

    async def digest(self, user_id: str, topic_id: str) -> dict[str, Any] | None:
        if await self._topics.find_by_id(topic_id, user_id) is None:
            return None
        found = await self._digests.find_by_topic(topic_id, user_id)
        return {
            "content": found.content if found else None,
            "up_to": found.watermark_date_key if found else None,
        }
