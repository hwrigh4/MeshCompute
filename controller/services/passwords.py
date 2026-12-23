"""Password hashing stays controller-side. High-entropy bearers use separate storage."""
import hashlib
import secrets
from threading import BoundedSemaphore

from fastapi import HTTPException
from pydantic import SecretStr

# OWASP's 32 MiB scrypt profile. Bound concurrent memory per controller process.
_slots = BoundedSemaphore(4)
_profile = "scrypt$32768$8$3"


def _derive(password: SecretStr, salt: bytes) -> str:
    if not _slots.acquire(blocking=False):
        raise HTTPException(429, "Authentication busy", headers={"Retry-After": "2"})
    try:
        key = hashlib.scrypt(password.get_secret_value().encode(), salt=salt,
                             n=32768, r=8, p=3, maxmem=64 * 1024 * 1024, dklen=32)
        return f"{_profile}${salt.hex()}${key.hex()}"
    finally:
        _slots.release()


def hash_password(password: SecretStr) -> str:
    return _derive(password, secrets.token_bytes(16))


def verify_password(password: SecretStr, stored: str | None) -> bool:
    # Perform the same expensive operation for an unknown username.
    salt = bytes.fromhex(stored.split("$")[-2]) if stored else secrets.token_bytes(16)
    return secrets.compare_digest(_derive(password, salt), stored or "")
