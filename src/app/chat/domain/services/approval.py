"""메신저에서 버튼 한 번으로 적용해도 되는지.

앱의 `POST /ai/proposals/{id}/apply` 규칙은 그대로다 — 여기서는 적용할 내용이 메시지에 모두 보이는
메신저에서만, 읽은 외부 데이터가 본인 커밋뿐일 때 확인 한 번을 줄인다.
"""

from typing import Any

_OWN_COMMITS = frozenset({"github", "ai_commit"})


def one_click(provenance: dict[str, Any] | None) -> bool:
    """출처를 모르면 False(안전한 쪽)."""
    if provenance is None:
        return False
    if not provenance.get("tainted"):
        return True
    return (
        not provenance.get("flagged")
        and not provenance.get("unverified_commits")
        and set(provenance.get("sources") or ()) <= _OWN_COMMITS
    )
