"""interactions 서명 검증 — Ed25519(`timestamp + 원문 본문`), 오래된 timestamp 거절.

문서: https://docs.discord.com/developers/interactions/overview
"""

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

MAX_SKEW_SECONDS = 300


def verify(
    public_key_hex: str, signature_hex: str, timestamp: str, body: bytes, now: float
) -> bool:
    try:
        if abs(now - int(timestamp)) > MAX_SKEW_SECONDS:
            return False
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        key.verify(bytes.fromhex(signature_hex), timestamp.encode() + body)
    except (InvalidSignature, ValueError, OverflowError):
        return False
    return True
