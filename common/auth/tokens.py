import hashlib
import secrets


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_token() -> tuple[str, str]:
    """Return a high-entropy bearer credential and its storage digest."""
    token = secrets.token_urlsafe(32)
    return token, token_digest(token)
