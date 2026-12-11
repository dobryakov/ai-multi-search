from __future__ import annotations

from fastapi import Header, HTTPException, status

from app.config import get_settings


class AuthError(Exception):
    """Bearer auth failure usable from FastAPI and ASGI middleware."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def authenticate_bearer(authorization: str | None) -> str:
    """Validate Authorization: Bearer. Fail-closed when API_KEYS is empty."""
    settings = get_settings()
    allowed = settings.api_key_set()
    if not allowed:
        raise AuthError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "API_KEYS not configured",
        )

    if not authorization or not authorization.lower().startswith("bearer "):
        raise AuthError(
            status.HTTP_401_UNAUTHORIZED,
            "Missing or invalid Authorization header",
        )

    token = authorization[7:].strip()
    if not token or token not in allowed:
        raise AuthError(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid API key",
        )
    return token


async def require_api_key(authorization: str | None = Header(default=None)) -> str:
    try:
        return authenticate_bearer(authorization)
    except AuthError as exc:
        headers = (
            {"WWW-Authenticate": "Bearer"}
            if exc.status_code == status.HTTP_401_UNAUTHORIZED
            else None
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
            headers=headers,
        ) from exc
