"""회고 템플릿·본문을 제목(#~######) 단위로 다루는 순수 함수.

모델은 제목마다 본문만 쓰고, 제목·순서는 서버가 템플릿(새 회고)이나 기존 본문(수정)에서 가져온다 —
모델이 템플릿을 무시하거나 건드리지 않은 부분을 다시 쓰는 일을 막는다.
"""

import re
from collections import Counter
from dataclasses import dataclass, replace

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")

PLACEHOLDER = {"ko": "(직접 채워 주세요)", "en": "(Fill this in yourself)"}


class UnknownHeadingError(ValueError):
    """템플릿·본문에 없는 제목. `valid` 는 쓸 수 있는 제목."""

    def __init__(self, heading: str, valid: list[str]) -> None:
        super().__init__(heading)
        self.heading = heading
        self.valid = valid


@dataclass(frozen=True)
class Section:
    line: str  # 제목 줄 원문
    heading: str
    level: int
    body: str  # 다음 제목 전까지의 원문(줄바꿈 포함)


@dataclass(frozen=True)
class Document:
    preamble: str  # 첫 제목 앞의 글
    sections: tuple[Section, ...]

    @property
    def headings(self) -> list[str]:
        return [s.heading for s in self.sections]


def parse(text: str) -> Document:
    """제목 단위로 나눈다. 코드 블록 안의 `#` 는 제목이 아니다."""
    preamble: list[str] = []
    sections: list[tuple[str, str, int, list[str]]] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        marker = _FENCE_RE.match(line)
        if marker:
            if fence is None:
                fence = marker.group(1)
            elif fence == marker.group(1):
                fence = None
        match = None if fence or marker else _HEADING_RE.match(line.rstrip("\r\n"))
        if match:
            sections.append((line, (match.group(2) or "").strip(), len(match.group(1)), []))
        elif sections:
            sections[-1][3].append(line)
        else:
            preamble.append(line)
    return Document(
        "".join(preamble),
        tuple(Section(line, heading, level, "".join(b)) for line, heading, level, b in sections),
    )


def _key(heading: str) -> str:
    return " ".join(heading.strip().lstrip("#").split()).casefold()


def _demote(body: str, level: int) -> str:
    """본문 속 제목이 섹션 경계를 깨지 않게 — 같은·높은 단계의 제목은 굵은 글씨로 바꾼다."""
    out = []
    fence = False
    for line in body.strip().splitlines():
        if _FENCE_RE.match(line):
            fence = not fence
        match = None if fence else _HEADING_RE.match(line)
        if match and len(match.group(1)) <= level:
            text = (match.group(2) or "").strip()
            line = f"**{text}**" if text else ""
        out.append(line)
    return "\n".join(out)


def _match(doc: Document, filled: list[tuple[str, str]]) -> tuple[dict[int, str], list[int]]:
    """(섹션 번호 → 새 본문, 짝이 없는 filled 번호). 같은 제목이 여럿이면 나온 순서대로 짝짓는다."""
    bodies: dict[int, str] = {}
    missing: list[int] = []
    for n, (heading, body) in enumerate(filled):
        index = next(
            (
                i
                for i, s in enumerate(doc.sections)
                if i not in bodies and _key(s.heading) == _key(heading)
            ),
            None,
        )
        if index is None:
            missing.append(n)
        else:
            bodies[index] = body
    return bodies, missing


def _absorbed(doc: Document, bodies: dict[int, str]) -> set[int]:
    """새 본문이 하위 제목까지 담아 보낸 하위 섹션 번호 — 그대로 두면 같은 섹션이 두 번 나온다.
    새 본문에 없는 하위 섹션은 남긴다(사용자 글을 잃지 않게)."""
    out: set[int] = set()
    for i, body in bodies.items():
        sent = Counter(
            _key(s.heading) for s in parse(body).sections if s.level > doc.sections[i].level
        )
        for k in range(i + 1, len(doc.sections)):
            if doc.sections[k].level <= doc.sections[i].level:
                break
            key = _key(doc.sections[k].heading)
            if k not in bodies and sent[key] > 0:
                sent[key] -= 1  # 같은 제목이 여럿이면 보낸 수만큼만
                out.add(k)
    return out


def fill_template(template: str, filled: list[tuple[str, str]], lang: str = "ko") -> str:
    """템플릿 순서 그대로 본문을 채운다. 채우지 않은 섹션은 템플릿 글이 있으면 그대로, 없으면
    "직접 채워 주세요" 로 남긴다(지어내지 않고 드러나게). 제목이 없는 템플릿은 본문만 잇는다."""
    doc = parse(template)
    if not doc.sections:
        return "\n\n".join(b.strip() for _, b in filled if b.strip())
    bodies, missing = _match(doc, filled)
    if missing:
        raise UnknownHeadingError(filled[missing[0]][0], doc.headings)
    absorbed = _absorbed(doc, bodies)
    parts = [doc.preamble.strip()]
    for i, section in enumerate(doc.sections):
        if i in absorbed:
            continue
        parts.append(section.line.strip())
        following = doc.sections[i + 1] if i + 1 < len(doc.sections) else None
        if i in bodies:
            parts.append(_demote(bodies[i], section.level))
        elif section.body.strip():
            parts.append(section.body.strip())
        elif following is None or following.level <= section.level:
            parts.append(PLACEHOLDER.get(lang, PLACEHOLDER["en"]))
    return "\n\n".join(p for p in parts if p)


def merge_sections(content: str, filled: list[tuple[str, str]], template: str = "") -> str:
    """보낸 섹션만 바꾼다 — 나머지는 한 글자도 바꾸지 않는다.

    본문에 없지만 템플릿에 있는 제목은 끝에 붙인다. 제목이 하나도 없는 회고는 빈 제목("")으로
    전체를 바꾼다."""
    doc = parse(content)
    if not doc.sections and len(filled) == 1 and not _key(filled[0][0]):
        return filled[0][1].strip()
    bodies, missing = _match(doc, filled)
    absorbed = _absorbed(doc, bodies)
    sections = [
        replace(
            s,
            line=s.line if s.line.endswith("\n") else s.line + "\n",
            body=f"\n{_demote(bodies[i], s.level)}\n\n",
        )
        if i in bodies
        else s
        for i, s in enumerate(doc.sections)
        if i not in absorbed
    ]
    out = doc.preamble + "".join(s.line + s.body for s in sections)
    if bodies and max(i for i in range(len(doc.sections)) if i not in absorbed) in bodies:
        out = out.rstrip("\n")
    known = parse(template)
    for n in missing:
        heading, body = filled[n]
        added = next(
            (s for s in known.sections if _key(heading) and _key(s.heading) == _key(heading)), None
        )
        if added is None:
            raise UnknownHeadingError(heading, doc.headings or [""])
        out = f"{out.rstrip()}\n\n{added.line.strip()}\n\n{_demote(body, added.level)}".lstrip()
    return out
