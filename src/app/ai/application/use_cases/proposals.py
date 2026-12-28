"""AI 제안(5b) — 적용(고른 항목만), 되돌리기, 넘기기.

적용은 요청 트랜잭션 하나에서 한다 — 한 항목이라도 실패하면 전부 롤백된다.
- 종류별 방법(`services/appliers/`) — 어떤 것이든 그 모듈의 API 와 같은 규칙·후속 작업을 탄다
- 적용 전, 제안이 본 값(before)과 지금 값이 다르면 409 AI_PROPOSAL_STALE(그사이 사용자가 고침).
되돌리기는 적용한 것만 — 만든 할 일은 지우고, 바꾼 할 일은 이전 값으로. 적용 뒤 사용자가
또 고쳤으면 그 항목은 건드리지 않고 `skipped` 로 알려 준다. 되돌릴 수 없는 제안(GitHub 로 보내기,
태그 합치기, AI 요약 만들기)은 409 AI_PROPOSAL_STATE_INVALID.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from app.ai.application.ports import RetroPort, TodoPort, WorkspacePorts
from app.ai.application.services.appliers import build_appliers
from app.ai.application.services.appliers.base import proposal_source
from app.ai.application.services.learning import LearningService
from app.ai.application.services.proposal_view import proposal_provenance
from app.ai.domain.exceptions.exceptions import (
    AiProposalAlreadyAppliedException,
    AiProposalConfirmRequiredException,
    AiProposalItemsInvalidException,
    AiProposalNotFoundException,
    AiProposalStaleException,
    AiProposalStateInvalidException,
)
from app.ai.domain.models.conversation import Proposal
from app.ai.domain.repositories.repository import IProposalRepository


@dataclass(frozen=True)
class UndoResult:
    proposal: Proposal
    skipped: list[str]


class ProposalsUseCase:
    def __init__(
        self,
        repo: IProposalRepository,
        todos: TodoPort,
        retros: RetroPort,
        learning: LearningService,
        workspace: WorkspacePorts = WorkspacePorts(),  # noqa: B008  (불변 값)
    ) -> None:
        self._repo = repo
        self._learning = learning
        self._appliers = build_appliers(todos, retros, workspace)

    async def _get(self, user_id: str, proposal_id: str) -> Proposal:
        proposal = await self._repo.find_by_id(proposal_id, user_id, for_update=True)
        if proposal is None:
            raise AiProposalNotFoundException()
        return proposal

    async def get(self, user_id: str, proposal_id: str) -> Proposal:
        proposal = await self._repo.find_by_id(proposal_id, user_id)
        if proposal is None:
            raise AiProposalNotFoundException()
        return proposal

    async def list_by_conversation(self, conversation_id: str) -> list[Proposal]:
        return await self._repo.list_by_conversation(conversation_id)

    async def apply(
        self,
        user_id: str,
        proposal_id: str,
        item_keys: list[str] | None,
        confirm_untrusted: bool = False,
        commit_origin: bool = False,
    ) -> Proposal:
        proposal = await self._get(user_id, proposal_id)
        if proposal.status == "applied":
            raise AiProposalAlreadyAppliedException()
        if proposal.status != "pending":
            raise AiProposalStateInvalidException(f"Proposal is {proposal.status}.")
        provenance = proposal_provenance(proposal)
        if provenance["confirmRequired"] and not confirm_untrusted:
            # 프롬프트 주입으로 만든 제안일 수 있다 — 화면이 경고를 보여 주고 사용자가 다시 확인해야.
            raise AiProposalConfirmRequiredException(
                "This proposal was made after reading data written by others.",
                details=[{"sources": provenance["sources"], "flagged": provenance["flagged"]}],
            )
        items = proposal.items
        if item_keys is not None:
            unknown = set(item_keys) - {i["key"] for i in items}
            if unknown:
                raise AiProposalItemsInvalidException(f"Unknown items: {sorted(unknown)}")
            items = [i for i in items if i["key"] in item_keys]
        if not items:
            raise AiProposalItemsInvalidException("No items selected.")

        applier = self._appliers[proposal.kind]
        stale = [
            {k: i[k] for k in ("key", "todoId", "entryId") if k in i}
            for i in items
            if await applier.is_stale(user_id, i)
        ]
        if stale:
            raise AiProposalStaleException("Data changed since the proposal.", details=stale)

        # 오염된 제안으로 만든 할 일·회고는 출처를 남긴다 — 다음 차례에 '사용자가 쓴 데이터' 로
        # 세탁되지 않게. 확인이 필요 없는 것은 커밋만 읽은 회고뿐이라 그렇게 남긴다 — 다음 날 그
        # 회고를 읽어도 커밋을 읽은 것과 같게.
        # commit_origin 은 메신저 전용(앱 라우터는 넘기지 않는다): 읽은 외부 데이터가
        # 본인 커밋뿐이고 내용을 다 본 채 한 번에 승인한 것은 할 일·회고 모두 `ai_commit`.
        origin = None
        if provenance["tainted"]:
            confirm = provenance["confirmRequired"] and not commit_origin
            origin = "ai_tainted" if confirm else "ai_commit"
        applied = {i["key"]: await applier.apply(user_id, proposal, i, origin) for i in items}

        now = datetime.now(UTC)
        return await self._repo.save(
            replace(proposal, status="applied", applied=applied, applied_at=now, updated_at=now)
        )

    async def undo(self, user_id: str, proposal_id: str) -> UndoResult:
        proposal = await self._get(user_id, proposal_id)
        if proposal.status != "applied" or not proposal.applied:
            raise AiProposalStateInvalidException("Proposal is not applied.")
        if not proposal.undoable:
            raise AiProposalStateInvalidException("This proposal cannot be undone.")
        applier = self._appliers[proposal.kind]
        skipped: list[str] = []
        reverted: list[str] = []
        # 적용한 순서의 반대로 — 같은 제안 안에서 이어진 변경(태그 a→b, b→c)이 풀리게.
        for item in reversed(proposal.items):
            record = proposal.applied.get(item["key"])
            if record is None:
                continue
            if not await applier.undo(user_id, item, record):
                skipped.insert(0, item["key"])
            elif "todo_id" in record and not record["created"]:
                reverted.append(record["todo_id"])
        if reverted:
            # 되돌린 항목이 적용 때 남긴 학습 기록(옮김·시간 정함)을 지운다.
            # 건너뛴 항목의 기록은 남긴다.
            await self._learning.forget_source(user_id, proposal_source(proposal), reverted)
        now = datetime.now(UTC)
        saved = await self._repo.save(replace(proposal, status="undone", updated_at=now))
        return UndoResult(saved, skipped)

    async def dismiss(self, user_id: str, proposal_id: str) -> Proposal:
        proposal = await self._get(user_id, proposal_id)
        if proposal.status != "pending":
            raise AiProposalStateInvalidException(f"Proposal is {proposal.status}.")
        return await self._repo.save(
            replace(proposal, status="dismissed", updated_at=datetime.now(UTC))
        )
