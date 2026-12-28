"""structlog 초기화 — API·워커 공통, 프로세스당 한 번.

- structlog 와 stdlib 로거(uvicorn·celery·sqlalchemy 등)를 같은 JSON 한 줄 포맷으로 stdout 에 쓴다.
  컨테이너 로그 수집기가 한 형식만 파싱하면 되고, request_id/task_id 로 서비스 간 추적이 된다.
- contextvars(request_id, user_id, task_id …)가 모든 로그 줄에 자동으로 붙는다.
- 레벨은 env `LOG_LEVEL`(기본 INFO).

예전에는 security logger 를 처음 가져올 때만 설정돼, 그 전의 로그와 워커 로그는 포맷이 달랐다.
"""
import logging
import os
import re
import sys

import structlog

_CONFIGURED = False

# INFO 에서 요청 URL 을 통째로 남긴다 — Calendar syncToken/pageToken 같은 쿼리 파라미터가 로그에
# 새지 않도록 WARNING 이상만. boto3·botocore 는 DEBUG 에서 서명 과정(CanonicalRequest·
# StringToSign·Signature)을 남겨, 로그만으로 내보내기 서명 URL(5분)을 되살릴 수 있다 — LOG_LEVEL 과
# 무관하게 WARNING 이상만.
_QUIET_LOGGERS = ("httpx", "httpcore", "boto3", "botocore", "s3transfer", "urllib3")

# 쿼리스트링에 실리는 bearer 값 — 내보내기 다운로드(`/exports/{id}/download?token=`, 24시간 유효)·
# 메일 구독 해지 링크. uvicorn access log 는 쿼리까지 남기므로 값만 가린다.
_SECRET_QUERY = re.compile(r"([?&](?:token|access_token)=)[^&#\s\"]*", re.IGNORECASE)


# OAuth callback(로그인·캘린더·메신저)의 일회용 code 와 state.
# 이름이 흔해 callback 경로에서만 가린다.
_CALLBACK_QUERY = re.compile(r"([?&](?:code|state)=)[^&#\s\"]*", re.IGNORECASE)


def mask_query_secrets(text: str) -> str:
    """`?token=abc&x=1` → `?token=***&x=1`. 다른 파라미터·경로는 그대로."""
    if "/callback?" in text:
        text = _CALLBACK_QUERY.sub(r"\1***", text)
    return _SECRET_QUERY.sub(r"\1***", text)


class _MaskQuerySecretsFilter(logging.Filter):
    """uvicorn access log 의 토큰을 가린다 — args = (client, method, full_path, ver, status)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                mask_query_secrets(a) if isinstance(a, str) else a for a in record.args
            )
        if isinstance(record.msg, str):
            record.msg = mask_query_secrets(record.msg)
        return True


def configure_logging(level: str | None = None) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    level_name = (level or os.environ.get("LOG_LEVEL") or "INFO").upper()

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
    ]
    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(ensure_ascii=False),
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level_name)

    # uvicorn/celery 가 자체 핸들러를 달아 두면 같은 줄이 다른 포맷으로 두 번 찍힌다.
    # 핸들러를 떼고 루트로 모은다.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "celery", "celery.app.trace"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _MaskQuerySecretsFilter) for f in access.filters):
        access.addFilter(_MaskQuerySecretsFilter())

    _CONFIGURED = True
