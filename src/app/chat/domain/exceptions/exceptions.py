from app.shared.domain.exceptions.base import BaseAppException


class ChatProviderUnavailableException(BaseAppException):
    """서버에 그 메신저 설정이 없다(slack 은 아직 지원하지 않음)."""

    code = "CHAT_PROVIDER_UNAVAILABLE"


class ChatNotConnectedException(BaseAppException):
    code = "CHAT_NOT_CONNECTED"


class ChatAccountAlreadyLinkedException(BaseAppException):
    """그 메신저 계정은 다른 ARCHIVE 계정에 연결돼 있다."""

    code = "CHAT_ACCOUNT_ALREADY_LINKED"


class ChatOAuthFailedException(BaseAppException):
    code = "CHAT_OAUTH_FAILED"


class ChatDeliveryBlockedException(BaseAppException):
    """상대에게 DM 을 보낼 수 없다(공통 서버 없음·DM 차단)."""

    code = "CHAT_DELIVERY_BLOCKED"


class ChatSendRateLimitedException(BaseAppException):
    code = "CHAT_SEND_RATE_LIMITED"
