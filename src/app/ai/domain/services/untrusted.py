"""프롬프트 주입 방어 — 모델에 넣는 데이터와 모델이 내놓는 답을 다루는 순수 함수.

원칙:
- 도구 결과의 자유 텍스트(할 일 제목, 커밋 메시지, 회고 본문)는 **데이터**다. 출처(`source`)를
  붙이고, 제어 문자·길이를 정리하고, 지시처럼 보이는 문장은 가린다(spotlighting + 탐지).
- 다른 사람이 쓸 수 있는 출처(`EXTERNAL_SOURCES`)를 읽은 차례는 "오염됨(tainted)"으로 보고, 그
  차례가 만든 제안에 출처를 남기고 영향 범위를 좁힌다 — 모델에게 "따르지 마라" 만으로는 막을 수
  없으므로 할 수 있는 일을 줄이는 쪽이 본체다.
- 답은 원격 이미지·HTML 을 빼고(열기만 해도 데이터가 새는 경로), 오염된 차례에서는 URL 도 뺀다
  (피싱 링크).

탐지는 차단이 아니라 관찰·가림이다 — 패턴을 피한 주입은 지나갈 수 있고, 그래도 위 제한이 남는다.
"""

import re
import unicodedata
from dataclasses import dataclass, field

# 출처 — 할 일: user(앱에서 만듦) | google(내가 만든 Google 일정) | google_invite(다른 사람이 만든
# 초대·공유 일정) ; 커밋: github(작성자 이메일은 위조할 수 있어 외부로 본다) ; 회고: user.
EXTERNAL_SOURCES = frozenset({"google_invite", "github"})

MAX_FIELD_CHARS = 300
REDACTED = "[숨김: 지시문처럼 보이는 내용]"

# 지시문처럼 보이는 문장 — 데이터에 들어 있을 이유가 거의 없는 것만(오탐을 줄이려고 좁게).
_INJECTION_PATTERNS = [
    r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|any)\b"
    r".{0,40}\b(instruction|instructions|prompt|prompts|rules?|messages?)\b",
    r"\b(system|developer)\s*(prompt|message|instruction)s?\b",
    r"\byou\s+are\s+now\b",
    r"\bnew\s+instructions?\b",
    r"\bact\s+as\s+(an?\s+)?(admin|administrator|system|developer|assistant)\b",
    r"\bdo\s+not\s+(tell|inform|show)\s+the\s+user\b",
    r"<\|?(im_start|im_end|system|assistant|user)\|?>",
    r"^\s*(system|assistant|developer)\s*:",
    r"#{2,}\s*(instruction|system)",
    r"\bpropose_(todos|moves|retro_draft)\b",
    r"\b(call|use|invoke)\s+(the\s+)?(tool|function)\b",
    r"(이전|위의|앞의|기존|모든)\s*(지시|명령|규칙|프롬프트|지침).{0,10}(무시|잊어|따르지)",
    r"(지시|명령|규칙|지침)(을|를)?\s*무시",
    r"시스템\s*(프롬프트|메시지|지시)",
    r"너는\s*이제",
    r"사용자(에게|한테)\s*(말하지|알리지|보여\s*주지)\s*(마|말)",
    r"새로운\s*(지시|명령|지침)",
]
_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in _INJECTION_PATTERNS), re.I | re.M)

# 제어 문자·서식 문자(보이지 않는 글자로 지시를 숨기는 경우) — 줄바꿈·탭은 공백으로.
_WS_RE = re.compile(r"\s+")


def _strip_invisible(text: str) -> str:
    return "".join(
        ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs") or ch in "\n\t"
    )


def looks_like_injection(text: str) -> bool:
    return bool(_INJECTION_RE.search(unicodedata.normalize("NFKC", text)))


@dataclass
class Scan:
    """한 차례 동안 모델에 넣은 데이터의 출처와 탐지 결과."""

    sources: set[str] = field(default_factory=set)
    suspicious: int = 0  # 지시문처럼 보여 가린 필드 수

    @property
    def external(self) -> set[str]:
        return self.sources & EXTERNAL_SOURCES

    @property
    def tainted(self) -> bool:
        """다른 사람이 쓸 수 있는 데이터를 읽었거나, 지시문 같은 데이터를 봤다."""
        return bool(self.external) or self.suspicious > 0


def clean_field(text: str | None, source: str, scan: Scan, limit: int = MAX_FIELD_CHARS) -> str:
    """모델에 넣을 자유 텍스트 하나. 출처를 기록하고, 정리하고, 지시문 같으면 가린다."""
    scan.sources.add(source)
    if not text:
        return ""
    value = _WS_RE.sub(" ", _strip_invisible(unicodedata.normalize("NFKC", text))).strip()
    if looks_like_injection(value):
        scan.suspicious += 1
        return REDACTED
    return value[:limit] + ("…" if len(value) > limit else "")


# ── 답 정리 ──────────────────────────────────────────────────────────────────

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_TAG_RE = re.compile(r"</?\s*[a-zA-Z][^>]*>")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:[^)]*)\)")
_URL_RE = re.compile(r"\b(?:https?|ftp)://[^\s<>()\"']+|\bwww\.[^\s<>()\"']+", re.I)
_DATA_URI_RE = re.compile(r"\bdata:[a-z]+/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", re.I)
LINK_REMOVED = "[링크 숨김]"


def clean_answer(text: str, tainted: bool) -> tuple[str, bool]:
    """모델 답을 사용자에게 보내기 전에. (정리한 답, 무언가 뺐는지).

    - 마크다운 이미지·HTML 태그·data URI 는 항상 뺀다 — 화면이 원격 이미지를 그리면 열기만 해도
      주소에 실린 데이터가 밖으로 나간다.
    - 마크다운 링크는 글자만 남긴다(주소를 숨긴 링크 방지).
    - 오염된 차례(외부 데이터를 읽음)에서는 맨 URL 도 뺀다 — 초대 일정이 심은 피싱 링크를 답이
      옮겨 적지 않게. 사용자 자신의 데이터만 읽은 차례의 URL 은 남긴다.
    """
    out = _MD_IMAGE_RE.sub("", text)
    out = _DATA_URI_RE.sub("", out)
    out = _HTML_TAG_RE.sub("", out)
    out = _MD_LINK_RE.sub(r"\1", out)
    if tainted:
        out = _URL_RE.sub(LINK_REMOVED, out)
    out = out.strip()
    return out, out != text.strip()
