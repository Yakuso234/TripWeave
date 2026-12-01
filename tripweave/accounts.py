"""Password verification and opaque sessions for the local workbench."""

from hashlib import scrypt, sha256
from hmac import compare_digest
from secrets import token_bytes, token_hex, token_urlsafe

SESSION_COOKIE = "tripweave_session"
SESSION_SECONDS = 7 * 24 * 3600


def password_digest(password: str, salt: bytes) -> str:
    return scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024**2).hex()


def password_record(password: str) -> tuple[str, str]:
    salt = token_bytes(16)
    return salt.hex(), password_digest(password, salt)


def password_matches(password: str, salt: str, digest: str) -> bool:
    return compare_digest(password_digest(password, bytes.fromhex(salt)), digest)


def session_token() -> str:
    return token_urlsafe(32)


def session_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def account_id() -> str:
    return token_hex(10)
