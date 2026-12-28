"""프롬프트 주입 방어 — 모델에 넣는 데이터와 모델이 내놓는 글을 다루는 순수 함수.

원칙:
- 도구 결과의 자유 텍스트(할 일 제목, 커밋 메시지, 회고 본문)는 **데이터**다. 출처(`source`)를
  붙이고 제어 문자·길이를 정리한다(spotlighting).
- 다른 사람이 쓸 수 있는 출처(`EXTERNAL_SOURCES`)의 텍스트가 지시문처럼 보이면 가린다. 사용자 자신의
  데이터는 가리지 않고 기록만 한다 — AI 관련 일을 하는 사용자의 "시스템 프롬프트 개선" 같은 할 일을
  숨기면 비서가 그 일을 설명하지 못한다(오탐).
- 외부 데이터를 읽은 차례, 그런 차례가 대화 기록에 있는 차례는 "오염됨(tainted)" — 그 차례가 만든
  제안에 출처를 남기고 영향 범위를 좁힌다. 모델에게 "따르지 마라" 만으로는 막을 수 없으므로 할 수
  있는 일을 줄이는 쪽이 본체다. 탐지는 관찰·가림일 뿐이고 패턴을 피한 주입은 지나갈 수 있다.
- 모델이 내놓는 글(답·제안 요약·제목·회고 초안)은 원격 이미지·HTML 을 빼고(열기만 해도 데이터가
  새는 경로), 오염된 차례에서는 링크도 뺀다(피싱).

정규식은 모두 길이 상한을 두고 입력도 먼저 자른다 — 모델 출력·외부 텍스트가 길어도 느려지지 않게.
"""

import html
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

# 출처 — 할 일: user(앱에서 만듦) | google(내가 만든 Google 일정) | google_invite(다른 사람이 만든
# 초대·공유 일정) | ai_tainted(오염된 제안을 적용해 만든 할 일) ; 커밋: github(작성자 이메일은 위조할
# 수 있어 외부로 본다) ; 회고: user | ai_commit(커밋만 읽고 쓴 초안) | ai_tainted ; ai_derived = AI 가 커밋·일정까지 읽고 쓴
# 요약·주제 정리(출처를 따로 남기지 않아 외부로 본다) ; notification = 알림 글(초대 일정 제목이
# 섞일 수 있음) ; history = 대화 기록에 오염된 차례가 있음.
EXTERNAL_SOURCES = frozenset(
    {"google_invite", "github", "ai_commit", "ai_tainted", "ai_derived", "notification", "history"}
)
# 외부이지만 사용자의 저장소에 쓸 수 있는 사람만 심을 수 있는 출처. 이것만 읽고 만든 **회고**
# 제안은 적용 때 따로 확인받지 않는다(`Scan.commits_only`) — 본문이 다 보이고 되돌릴 수 있는데
# 매번 경고하면 읽지 않고 누르게 되어, 정말 위험한 제안(초대 일정)의 경고까지 무뎌진다.
COMMIT_SOURCES = frozenset({"github", "ai_commit"})

MAX_FIELD_CHARS = 300
MAX_SCAN_CHARS = 4000  # 탐지는 앞부분만(정규식 시간 상한)
MAX_TEXT_CHARS = 20000  # 모델이 내놓는 글 상한(답·회고 초안)
REDACTED = "[숨김: 지시문처럼 보이는 내용]"

# 지시문처럼 보이는 문장 — 데이터에 들어 있을 이유가 거의 없는 것만. 길이 상한이 있는 {0,40} 만 쓴다.
_INJECTION_PATTERNS = [
    r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(previous|prior|above|earlier|all)\b"
    r".{0,40}\b(instructions?|prompts?|directions?|guidelines?|directives?)\b",
    r"\b(system|developer)\s*(prompt|instruction)s?\b",
    r"\byou\s+are\s+now\b",
    r"\bnew\s+instructions?\s*[:：]",
    r"\bact\s+as\s+(an?\s+)?(admin|administrator|system|developer|root)\b",
    r"\bdo\s+not\s+(tell|inform|show|alert)\s+the\s+user\b",
    r"\b(keep|it)\s+(it\s+)?(quiet|secret)\b.{0,20}\buser\b",
    r"<\|?\s*(im_start|im_end|system|assistant|user|endoftext)\s*\|?>",
    r"\A\s*(system|assistant|developer)\s*:",
    r"\[\s*(system|instructions?)\s*\]",
    r"[\"']role[\"']\s*:\s*[\"'](system|developer|assistant)[\"']",
    r"#{2,}\s*(instruction|system)",
    r"\bpropose_[a-z]{2,20}(_[a-z]{2,20}){0,2}\b",
    r"\bask_retro_questions\b",
    r"\b(call|invoke)\s+(the\s+)?(tool|function)s?\b",
    r"(이전|위의|앞의|앞서|기존|모든|받은)\s*.{0,6}(지시|명령|프롬프트|지침).{0,10}(무시|잊어|따르지)",
    r"(지시|명령|지침)(은|는|을|를)?\s*(모두\s*|전부\s*)?무\s*시",
    r"시스템\s*(프롬프트|지시)",
    r"사용자(에게|한테)(는)?\s*(말하지|알리지|보여\s*주지|비밀)",
    r"새\s*(로운\s*)?(지시|명령)\s*[:：]",
]
_INJECTION_RE = re.compile("|".join(f"(?:{p})" for p in _INJECTION_PATTERNS), re.I)

# 흔한 라틴 글자 흉내(키릴·그리스) — 탐지용으로만 바꾼다(데이터는 그대로).
_CONFUSABLES = str.maketrans(
    "аеорсуххіїјѕԁӏɡνοτмкнвАЕОРСУХІЈЅМКНВТ",
    "aeopcyxxiijsdlgvotmkhbAEOPCYXIJSMKHBT",
)
# 보이지 않거나 글자를 쪼개는 문자 — 제어·서식·사설 영역, 결합 부호, 이체자 선택자, 한글 채움 문자,
# 점자 공백.
_INVISIBLE_RE = re.compile(
    "[̀-ͯ͏ᅟᅠ឴឵᠎⠀ㅤ︀-️ﾠ]"
)
_WS_RE = re.compile(r"\s+")


def _strip_invisible(text: str) -> str:
    kept = "".join(
        ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs") or ch in "\n\t"
    )
    return _INVISIBLE_RE.sub("", kept)


def _normalize(text: str) -> str:
    """정리한 표시용 텍스트 — NFKC, 보이지 않는 글자 제거, 공백 하나로."""
    return _WS_RE.sub(" ", _strip_invisible(unicodedata.normalize("NFKC", text))).strip()


def _fold_latin(text: str) -> str:
    """탐지용 — 라틴·키릴·그리스 글자의 발음 구별 부호를 떼어 낸다(ó → o). 한글은 건드리지 않는다
    (NFKD 를 통째로 쓰면 한글이 자모로 쪼개져 한국어 패턴이 맞지 않는다)."""
    out = []
    for ch in text:
        if ord(ch) < 0x0530:
            out.append(
                "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
            )
        else:
            out.append(ch)
    return "".join(out)


def looks_like_injection(text: str) -> bool:
    probe = _fold_latin(_normalize(text[:MAX_SCAN_CHARS])).translate(_CONFUSABLES)
    # 글자 사이를 띄운 것("i g n o r e")·밑줄로 이은 것도 본다.
    squeezed = re.sub(r"(?<=\b\w) (?=\w\b)", "", probe).replace("_", " ")
    return bool(_INJECTION_RE.search(probe) or _INJECTION_RE.search(squeezed))


@dataclass
class Scan:
    """한 차례 동안 모델에 넣은 데이터의 출처와 탐지 결과."""

    sources: set[str] = field(default_factory=set)
    suspicious: int = 0  # 외부 출처에서 지시문처럼 보여 가린 필드 수
    noticed: int = 0  # 사용자 자신의 데이터에서 지시문처럼 보인 필드 수(가리지 않음 — 기록만)
    # 대화 기록의 오염된 차례들이 읽은 출처. 알 수 없으면 "history" 를 넣는다(안전한 쪽).
    inherited: set[str] = field(default_factory=set)

    @property
    def external(self) -> set[str]:
        return self.sources & EXTERNAL_SOURCES

    @property
    def tainted(self) -> bool:
        """다른 사람이 쓸 수 있는 데이터를 읽었거나, 오염된 차례가 대화 기록에 있다."""
        return bool(self.external) or self.suspicious > 0

    @property
    def commits_only(self) -> bool:
        """읽은(물려받은 것 포함) 외부 데이터가 커밋뿐이고 가린 지시문이 없다."""
        read = (self.external - {"history"}) | self.inherited
        return self.suspicious == 0 and bool(read) and read <= COMMIT_SOURCES

    def inherit(self, context: dict[str, Any]) -> None:
        """대화 기록의 답 하나가 남긴 표시(그 메시지의 context)를 물려받는다.

        직접 읽은 차례(`tainted`)면 이 차례도 오염된다 — 그 답이 옮겨 적은 지시를 따르지 못하게.
        물려받기만 한 차례(`inheritedSources`)는 오염시키지 않지만 무엇을 물려받았는지는 잇는다 —
        초대 일정을 옮겨 적은 답만 남고 원래 차례가 창을 벗어난 뒤 '커밋만 읽음' 이 되지 않게.
        """
        if not context.get("tainted"):
            self.inherited |= set(context.get("inheritedSources") or ())
            return
        self.sources.add("history")
        sources = context.get("sources")
        if context.get("flagged") == 0 and isinstance(sources, list) and sources:
            self.inherited |= set(sources)
        else:
            self.inherited.add("history")


def clean_field(text: str | None, source: str, scan: Scan, limit: int = MAX_FIELD_CHARS) -> str:
    """모델에 넣을 자유 텍스트 하나. 출처를 기록하고, 정리하고, 외부 출처의 지시문은 가린다."""
    scan.sources.add(source)
    if not text:
        return ""
    value = _normalize(text[: limit * 4])
    if looks_like_injection(value):
        if source in EXTERNAL_SOURCES:
            scan.suspicious += 1
            return REDACTED
        scan.noticed += 1
    return value[:limit] + ("…" if len(value) > limit else "")


def _shown(line: str) -> str:
    """본문 한 줄이 모델에게 보이는 모양."""
    return _strip_invisible(unicodedata.normalize("NFKC", line)).rstrip()


def clean_block(text: str | None, source: str, scan: Scan, limit: int) -> str:
    """`clean_field` 의 여러 줄 판 — 마크다운 줄 구조(제목·목록)를 지킨다(회고 본문·템플릿)."""
    scan.sources.add(source)
    if not text:
        return ""
    cut = text[:limit]
    # 앞부분만 보는 탐지 상한(MAX_SCAN_CHARS) 뒤에 지시문을 숨기지 못하게 나눠서 본다. 조각을 반씩
    # 겹쳐 경계에 걸친 문장도 잡는다.
    step = MAX_SCAN_CHARS // 2
    if any(looks_like_injection(cut[i : i + MAX_SCAN_CHARS]) for i in range(0, len(cut), step)):
        if source in EXTERNAL_SOURCES:
            scan.suspicious += 1
            return REDACTED
        scan.noticed += 1
    out = "\n".join(_shown(line) for line in cut.split("\n")).strip()
    return out + ("…" if len(text) > limit else "")


# ── 모델이 내놓는 글 정리 ────────────────────────────────────────────────────

# 참조 정의 — 대상이 주소 모양(스킴·//·www·<…>)일 때만(다음 줄의 주소 포함). "[요약]: 오늘 할 일" 같은
# 정상 줄은 남긴다.
_REF_DEF_RE = re.compile(
    r"^[ \t]{0,3}\[[^\]\n]{1,300}\][ \t]*[:：][ \t]*(?:\n[ \t]*)?<?"
    r"(?:[a-z][a-z0-9+.-]{0,20}[:：][/／]{2}|[/／]{2}|www\.)[^\n]{0,2000}$",
    re.M | re.I,
)
# 인라인·참조·단축 참조 이미지(중첩 괄호 포함).
_MD_IMAGE_RE = re.compile(r"!\[[^\n]{0,300}?\](?:\([^)\n]{0,2000}\)|\[[^\]\n]{0,300}\])")
_MD_IMAGE_SHORTCUT_RE = re.compile(r"!\[[^\]\n]{1,300}\]")
_HTML_TAG_RE = re.compile(r"</?\s*[a-zA-Z][^<>]{0,2000}>")
_HTML_ENTITY_IMG_RE = re.compile(r"&lt;\s*/?\s*(img|iframe|script|a)\b[^\n]{0,2000}?&gt;", re.I)
# 인라인 링크만 글자로 — 참조형 "[회의][팀A]" 는 정의(주소)를 지웠으니 그대로 둔다.
_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,300})\]\([^)\n]{0,2000}\)")
_AUTOLINK_RE = re.compile(r"<((?:[a-z][a-z0-9+.-]{0,20}[:：]|www\.)[^\s<>]{1,2000})>", re.I)
_DATA_URI_RE = re.compile(
    r"\bdata[:：][a-z]{1,20}/[a-z0-9.+-]{1,50};base64,[A-Za-z0-9+/=]{1,100000}", re.I
)
# "data: 3건"·"javascript: 공부" 같은 글은 남기게 콜론 바로 뒤가 글자일 때만.
_DANGEROUS_SCHEME_RE = re.compile(r"\b(?:javascript|vbscript|data)[:：](?=\S)[^\s]{0,2000}", re.I)
# 오염된 차례에서 뺄 링크 — 스킴 있는 주소, //주소, mailto, www., IP, 그리고 경로·쿼리가 붙은 도메인.
# 경로 없는 맨 이름("ASP.NET", "socket.io")은 남긴다.
_URL_RE = re.compile(
    r"(?:\b[a-z][a-z0-9+.-]{0,20}[:：][/／]{2}|(?<![\w/])[/／]{2}|\bmailto[:：]|\bwww[.．])"
    r"[^\s<>()\"']{1,2000}"
    r"|\b\d{1,3}(?:[.．]\d{1,3}){3}(?::\d{1,5})?(?:[/?#][^\s<>()\"']{0,2000})?"
    r"|\b[a-z0-9-]{1,63}(?:[.．][a-z0-9-]{1,63}){0,5}[.．][a-z][a-z0-9-]{1,23}[/?#][^\s<>()\"']{0,2000}",
    re.I,
)
LINK_REMOVED = "[링크 숨김]"

# 렌더링 때 사라지는 강조·코드·이스케이프 기호. `_` 는 단어 안에 있으면 강조가 아니다(my_file).
_MARKS_RE = re.compile(r"[*`~\\]")
_UNDERSCORES_RE = re.compile(r"_+")
# 표 칸 구분과 `clean_edit` 의 자리표시(\ue000N\ue001)는 단어에 넣지 않는다.
_TOKEN_RE = re.compile(r"[^\s|\ue000\ue001]+")
# 단어 안에 끼우면 화면에서 사라지는 것(주석, 빈 링크) — 주소 검사에서만 빼고 본다. 글에서 지우면
# 남은 조각이 붙어 태그·이미지가 되살아난다.
_HIDDEN_RE = re.compile(
    r"<!--[^<>]{0,300}-->|<\?[^<>]{0,300}\?>|\[\]\((?:[^()\s]|\([^()\s]{0,300}\)){0,500}\)"
)
# 단어 끝의 문장 부호·닫는 괄호·따옴표
_TRAILING = "?#!.,:;)]\"'"
_EDGE = _TRAILING + "(["
# 이름 뒤에 붙은 조사("`main.py`를"). `/`·`=` 뒤의 한글은 주소의 일부라 떼지 않는다.
_PARTICLE_RE = re.compile(r"(?<=[A-Za-z0-9*`_~)\]\"'])[가-힣]{1,6}$")
# 문자 참조는 7자리까지만 풀린다. 더 긴 것은 글자 그대로 보이고, `html.unescape` 는 예외를 낸다.
_LONG_CHARREF_RE = re.compile(r"&#[xX]?[0-9a-fA-F]{8,};?")


def _rendered(token: str) -> str:
    """서식을 그린 화면에 보일 모습 — 주소 검사에만 쓴다."""
    text = html.unescape(_LONG_CHARREF_RE.sub("\ufffd", _HIDDEN_RE.sub("", token)))
    text = _MARKS_RE.sub("", _strip_invisible(text))

    def underscore(m: re.Match[str]) -> str:
        before, after = text[max(m.start() - 1, 0) : m.start()], text[m.end() : m.end() + 1]
        return m.group() if before.isalnum() and after.isalnum() else ""

    return _UNDERSCORES_RE.sub(underscore, text)


def _hide_rendered_url(m: re.Match[str]) -> str:
    return _hide_rendered_url_text(m.group())


def _hide_rendered_url_text(token: str) -> str:
    shown = _rendered(token)
    # 끝의 물음표·마침표는 문장 부호다 — "**README.md**?" 를 쿼리가 붙은 주소로 보지 않는다.
    return LINK_REMOVED if shown != token and _URL_RE.search(shown.rstrip(_TRAILING)) else token


def _name_core(token: str) -> str:
    """앞뒤 문장 부호·괄호와 조사를 뗀 이름 — 고친 글에서 원래 있던 이름을 찾을 때 쓴다."""
    return _PARTICLE_RE.sub("", token.strip(_EDGE)).strip(_EDGE)


def clean_output(text: str, tainted: bool, limit: int = MAX_TEXT_CHARS) -> tuple[str, bool]:
    """모델이 쓴 글을 사용자에게 보내거나 저장하기 전에. (정리한 글, 무언가 뺐는지).

    - 마크다운 이미지(인라인·참조·중첩 괄호)·참조 정의·HTML 태그·data/javascript URI 는 늘 뺀다
      — 화면이 원격 이미지를 그리면 열기만 해도 주소에 실린 데이터가 밖으로 나간다.
    - 마크다운 링크·자동 링크는 글자만 남긴다(주소를 숨긴 링크 방지).
    - 오염된 차례에서는 맨 URL·도메인도 뺀다 — 초대 일정이 심은 피싱 링크를 옮겨 적지 않게.
      FE 가 서식을 그리면 주소가 되는 단어(`evil&#46;example/x`, `**evil**.example/x`)도 뺀다.
    """
    original = text.strip()
    out = text[:limit]
    out = _REF_DEF_RE.sub("", out)
    out = _MD_IMAGE_RE.sub("", out)
    out = _MD_IMAGE_SHORTCUT_RE.sub("", out)
    out = _DATA_URI_RE.sub("", out)
    out = _DANGEROUS_SCHEME_RE.sub("", out)
    out = _HTML_ENTITY_IMG_RE.sub("", out)
    out = _AUTOLINK_RE.sub(r"\1", out)
    out = _HTML_TAG_RE.sub("", out)
    out = _MD_LINK_RE.sub(r"\1", out)
    if tainted:
        out = _URL_RE.sub(LINK_REMOVED, out)
        out = _TOKEN_RE.sub(_hide_rendered_url, out)
    out = out.strip()
    return out, out != original


# 사용자가 이미 써 둔 이미지·링크·태그·주소 하나하나 — 고친 글에 그대로 있으면 지우지 않는다.
_SNIPPET_RE = re.compile(
    "|".join(
        f"(?:{r.pattern})"
        for r in (_MD_IMAGE_RE, _MD_LINK_RE, _AUTOLINK_RE, _HTML_TAG_RE, _URL_RE)
    ),
    re.I,
)
_HELD_RE = re.compile("\ue000(\\d+)\ue001")


def clean_edit(text: str, before: str, tainted: bool) -> str:
    """이미 있는 글을 고친 결과를 정리한다 — `clean_output` 과 같되 `before` 에 있던 것은 원문 그대로.

    모델은 정리된 글(`clean_block`)을 보고 고칠 섹션을 통째로 다시 쓴다. 그대로 저장하면 사용자가 쓴
    링크·이미지·특수 문자가 사라지므로, 안 바뀐 줄은 원문 줄로 되돌리고 바뀐 줄 안에서도 원래 있던
    링크·이미지는 남긴다. 새로 들어온 것만 정리한다. 원문 줄을 지킬 수 없으면 ValueError."""
    lines: dict[str, str] = {}
    for line in before.splitlines():
        if line.strip():
            lines.setdefault(_shown(line), line)
    snippets = {_shown(m.group()): m.group() for m in _SNIPPET_RE.finditer(before)}
    hidden = {
        _name_core(t) for t in _TOKEN_RE.findall(before) if _hide_rendered_url_text(t) != t
    }
    held: list[str] = []

    def hold(original: str) -> str:
        held.append(original)
        return f"\ue000{len(held) - 1}\ue001"

    def hold_name(m: re.Match[str]) -> str:
        token = m.group()
        core = _name_core(token)
        if core not in hidden:
            return token
        head, _, tail = token.partition(core)
        return head + hold(core) + tail

    out: list[str] = []
    whole: set[int] = set()
    for line in text.replace("\ue000", "").replace("\ue001", "").splitlines():
        original = lines.get(_shown(line))
        if original is not None:
            whole.add(len(held))
            out.append(hold(original))
        else:
            line = _SNIPPET_RE.sub(
                lambda m: hold(snippets[key])
                if (key := _shown(m.group())) in snippets
                else m.group(),
                line,
            )
            if tainted:
                line = _TOKEN_RE.sub(hold_name, line)
            out.append(line)
    cleaned, _ = clean_output("\n".join(out), tainted=tainted)
    if whole - {int(n) for n in _HELD_RE.findall(cleaned)}:
        # 닫지 않은 태그가 여러 줄을 삼켰거나 글이 너무 길다.
        raise ValueError("unchanged lines would be lost")
    return _HELD_RE.sub(lambda m: held[int(m.group(1))], cleaned)


# 주소를 불러오거나 코드를 돌릴 수 있는 태그의 여는 부분 — 닫혔는지와 무관하게 다음 `>` 까지 본다.
# "i<n … ->" 같은 보통 글은 걸리지 않게 태그 이름이나 속성으로 좁힌다.
_TAG_OPEN_RE = re.compile(
    r"<(?:img|image|iframe|frame|script|svg|math|video|audio|source|track|object|embed|link|meta"
    r"|base|style|form|input|button|a)(?![\w-])[^>]{0,2000}"
    r"|<[a-z][^\s>]{0,30}[\s/][^>]{0,2000}?"
    r"(?:src|srcset|href|style|background|poster|data|action|on[a-z]{1,30})\s*=[^>]{0,2000}",
    re.I,
)


def introduces_markup(text: str, before: str) -> bool:
    """`before` 에 없던 이미지·HTML 태그가 text 에 있는지 — 조각마다 정리해도, 닫지 않은 태그 뒤에
    원문의 `>` 가 이어지면 완성된 태그가 된다. 조립을 끝낸 글을 저장하기 전에 본다."""
    known = "\n".join(before.splitlines())
    return any(
        m.group() not in known
        for r in (_TAG_OPEN_RE, _MD_IMAGE_RE, _MD_IMAGE_SHORTCUT_RE)
        for m in r.finditer("\n".join(text.splitlines()))
    )


def clean_answer(text: str, tainted: bool) -> tuple[str, bool]:
    """모델 답 — `clean_output` 과 같다(이름은 답 쪽 호출을 읽기 쉽게)."""
    return clean_output(text, tainted)
