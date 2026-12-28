"""제안을 화면으로 내보내는 모양 — SSE `proposal` 이벤트와 REST 응답이 같은 값을 쓴다."""

from typing import Any

from app.ai.domain.models.conversation import Proposal


def proposal_view(p: Proposal) -> dict[str, Any]:
    return {
        "id": p.id,
        "kind": p.kind,
        "summary": p.payload.get("summary", ""),
        "items": p.items,
        "status": p.status,
        "undoable": p.undoable,
        "provenance": proposal_provenance(p),
    }


def proposal_provenance(p: Proposal) -> dict[str, Any]:
    """제안이 어떤 데이터를 읽은 뒤 만들어졌는지 — 화면이 경고를 띄우는 근거. 옛 행은 기본값."""
    raw = p.payload.get("provenance") or {}
    tainted = bool(raw.get("tainted", False))
    return {
        "tainted": tainted,
        "confirmRequired": bool(raw.get("confirm_required", tainted)),
        "sources": list(raw.get("sources") or []),
        "flagged": int(raw.get("flagged") or 0),
        "unattended": bool(raw.get("unattended", False)),
    }
