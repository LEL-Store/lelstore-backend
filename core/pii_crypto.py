"""Application-level encryption for sensitive seller PII stored in the DB.

Uses Fernet (AES-128-CBC + HMAC-SHA256) from the `cryptography` package. The
configured key can be a comma-separated list so keys can be rotated: the first
key encrypts new values, while every listed key is tried when decrypting.
"""

from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy.types import Text, TypeDecorator

from core.config import settings


class PIIEncryptionError(RuntimeError):
    """Raised when PII cannot be encrypted or decrypted safely."""


@lru_cache(maxsize=8)
def _cipher(raw_keys: str) -> MultiFernet:
    keys = [part.strip() for part in raw_keys.split(",") if part.strip()]
    if not keys:
        raise PIIEncryptionError(
            "PII_ENCRYPTION_KEY is not configured; refusing to store or read PII in plaintext"
        )
    try:
        return MultiFernet([Fernet(key.encode("utf-8")) for key in keys])
    except Exception as exc:
        raise PIIEncryptionError(
            "PII_ENCRYPTION_KEY must contain valid Fernet key(s)"
        ) from exc


def _get_cipher() -> MultiFernet:
    return _cipher((settings.PII_ENCRYPTION_KEY or "").strip())


def encrypt_pii(value: str) -> str:
    return _get_cipher().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt_pii(value: str) -> str:
    try:
        return _get_cipher().decrypt(str(value).encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise PIIEncryptionError(
            "Stored PII value could not be decrypted with the configured key"
        ) from exc
    except (UnicodeEncodeError, UnicodeDecodeError) as exc:
        raise PIIEncryptionError("Stored PII value is not valid ciphertext") from exc


def is_encrypted_pii(value: str | None) -> bool:
    if not value:
        return False
    try:
        decrypt_pii(value)
        return True
    except PIIEncryptionError:
        return False


class EncryptedString(TypeDecorator):
    """SQLAlchemy column type that encrypts strings on write and decrypts on read."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return encrypt_pii(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt_pii(value)
