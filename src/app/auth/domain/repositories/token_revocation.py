from abc import ABC, abstractmethod


class ITokenRevocationRepository(ABC):
    """철회할 외부(GitHub·Google) 토큰 — 계정 삭제와 같은 트랜잭션에 적고, 커밋된 뒤 워커가
    철회한다."""

    @abstractmethod
    async def add(
        self, user_id: str, provider: str, provider_user_id: str, token: str
    ) -> None: ...
