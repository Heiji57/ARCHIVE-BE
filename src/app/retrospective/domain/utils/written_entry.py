"""회고 본문에 사용자가 쓴 것이 있는지 판정한다.

FE 는 일간 회고를 여는 순간 활성 템플릿을 본문으로 저장하므로, 본문이 있다는 것만으로는 회고를
썼다고 볼 수 없다. 쓰지 않은 회고를 요약이 '회고 있는 날'로 보면 그날의 할 일이 빠진다.
"""
import re
from collections.abc import Iterable

# 뼈대만 있는 줄 — 제목, 구분선, 빈 목록·번호·체크박스·인용 표시.
_SKELETON_LINE = re.compile(
    r"#{1,6}(\s.*)?"
    r"|([-*_]\s*){3,}"
    r"|(>\s*)*(([-*+]|\d{1,2}[.)])\s*)?(\[[ xX]?\])?"
)


def _lines(text: str) -> list[str]:
    """공백(`&nbsp;` 포함)뿐인 줄을 뺀, 양끝 공백을 지운 줄들."""
    cleaned = text.replace("&nbsp;", " ")
    return [line.strip() for line in cleaned.splitlines() if line.strip()]


def is_written(content: str, templates: Iterable[str]) -> bool:
    """뼈대 줄만 있거나 사용자의 템플릿 본문 그대로면 False."""
    lines = _lines(content)
    if all(_SKELETON_LINE.fullmatch(line) for line in lines):
        return False
    return all(lines != _lines(template) for template in templates)
