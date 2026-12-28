"""chat 포트 → AI 제안. 적용·되돌리기·넘기기는 앱과 같은 유스케이스."""

from app.ai.application.use_cases.proposals import ProposalsUseCase
from app.ai.domain.exceptions.exceptions import AiProposalNotFoundException
from app.ai.domain.models.conversation import Proposal
from app.chat.application.ports import ChatProposal


def _view(p: Proposal) -> ChatProposal:
    return ChatProposal(
        id=p.id,
        kind=p.kind,
        status=p.status,
        items=p.items,
        provenance=p.payload.get("provenance"),
        applied=p.applied,
        undoable=p.undoable,
    )


class ChatProposalAdapter:
    def __init__(self, proposals: ProposalsUseCase) -> None:
        self._proposals = proposals

    async def list_for_conversation(self, conversation_id: str) -> list[ChatProposal]:
        return [_view(p) for p in await self._proposals.list_by_conversation(conversation_id)]

    async def get(self, user_id: str, proposal_id: str) -> ChatProposal | None:
        try:
            return _view(await self._proposals.get(user_id, proposal_id))
        except AiProposalNotFoundException:
            return None

    async def apply(
        self, user_id: str, proposal_id: str, item_keys: list[str], commit_origin: bool
    ) -> ChatProposal:
        # confirm_untrusted — 호출부(interactions)가 one_click 판정과 2차 확인을 마친 뒤에만 부른다.
        return _view(
            await self._proposals.apply(
                user_id,
                proposal_id,
                item_keys,
                confirm_untrusted=True,
                commit_origin=commit_origin,
            )
        )

    async def undo(self, user_id: str, proposal_id: str) -> list[str]:
        return (await self._proposals.undo(user_id, proposal_id)).skipped

    async def dismiss(self, user_id: str, proposal_id: str) -> None:
        await self._proposals.dismiss(user_id, proposal_id)
