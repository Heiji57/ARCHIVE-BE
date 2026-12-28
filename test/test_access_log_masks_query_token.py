"""access log 의 쿼리 토큰 가리기 — 내보내기 다운로드 URL(`?token=`, 24시간)이 로그에 남지 않게."""

import logging

import pytest

from app.shared.infrastructure.logger.setup import configure_logging, mask_query_secrets


def test_mask_query_secrets_hides_only_token_values():
    assert (
        mask_query_secrets("/api/v1/exports/exp_1/download?token=eyJ.abc.def")
        == "/api/v1/exports/exp_1/download?token=***"
    )
    assert mask_query_secrets("/x?a=1&token=s3cr3t&b=2") == "/x?a=1&token=***&b=2"
    assert mask_query_secrets("/x?access_token=s3cr3t#frag") == "/x?access_token=***#frag"
    # 다른 파라미터·이름이 비슷한 파라미터·경로는 그대로
    assert mask_query_secrets("/x?mytoken=1&tokens=2") == "/x?mytoken=1&tokens=2"
    assert mask_query_secrets("/api/v1/todos?date=2026-11-16") == "/api/v1/todos?date=2026-11-16"


def test_oauth_callback_code_and_state_are_hidden_only_on_callbacks():
    for path in (
        "/api/v1/chat/discord/callback",
        "/api/v1/auth/oauth/google/callback",
        "/api/v1/calendar/callback",
    ):
        assert (
            mask_query_secrets(f"{path}?code=s3cret&state=nonce&x=1")
            == f"{path}?code=***&state=***&x=1"
        )
    assert mask_query_secrets("/api/v1/settings?code=KR&state=a") == (
        "/api/v1/settings?code=KR&state=a"
    )


@pytest.fixture
def configured():
    # 호출 단계 전에 — configure_logging 은 루트 핸들러를 갈아 끼워 caplog 핸들러를 떼어 낸다.
    configure_logging()


def test_uvicorn_access_log_line_is_masked(configured, caplog):
    access = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        # uvicorn 의 access log 호출과 같은 모양
        access.info(
            '%s - "%s %s HTTP/%s" %d',
            "127.0.0.1:5000",
            "GET",
            "/api/v1/exports/exp_1/download?token=eyJ.secret.sig",
            "1.1",
            200,
        )
    message = caplog.records[-1].getMessage()
    assert "eyJ.secret.sig" not in message
    assert "/api/v1/exports/exp_1/download?token=***" in message



def test_boto_loggers_stay_quiet_even_at_debug(monkeypatch):
    """DEBUG 에서도 botocore 가 서명 과정(서명 URL 을 되살릴 수 있는 값)을 남기지 않는다."""
    from app.shared.infrastructure.logger import setup

    root = logging.getLogger()
    old_level = root.level
    monkeypatch.setattr(setup, "_CONFIGURED", False)
    setup.configure_logging("DEBUG")
    try:
        assert root.isEnabledFor(logging.DEBUG)
        for name in ("boto3", "botocore", "botocore.auth", "s3transfer", "urllib3"):
            assert not logging.getLogger(name).isEnabledFor(logging.DEBUG), name
    finally:
        root.setLevel(old_level)
