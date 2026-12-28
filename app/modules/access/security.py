import hashlib
import secrets
from datetime import datetime, timezone
from uuid import uuid4

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.modules.companies.api import Error

hasher = PasswordHasher(type=Type.ID, memory_cost=65536, time_cost=3, parallelism=2)
dummy_hash = hasher.hash(secrets.token_urlsafe(32))


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def matches(encoded: str, password: str) -> bool:
    try:
        return hasher.verify(encoded, password)
    except VerificationError:
        return False


def clock(db: Session) -> datetime:
    return db.scalar(select(func.clock_timestamp())).astimezone(timezone.utc)


class Failure(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code


def failure_response(request: Request, exc: Failure) -> JSONResponse:
    message = ("SMS недоступны. Попробуйте email." if exc.code in ("sms_limit", "sms_unavailable")
               else "Запрос отклонён")
    error = Error(code=exc.code, message=message, request_id=uuid4())
    headers = {"Cache-Control": "no-store"}
    if exc.status == 503:
        headers["Retry-After"] = "1"
    return JSONResponse(error.model_dump(mode="json"), status_code=exc.status, headers=headers)


async def invalid_input(request: Request, exc: Exception) -> JSONResponse:
    # Стандартный ответ валидации может содержать пароль или токен из запроса.
    return failure_response(request, Failure(422, "invalid_input"))


def throttle(request: Request, operation: str, account: str | None = None, *,
             platform: bool = False, bot_source: str | None = None) -> None:
    """Счётчик фиксируется до основной транзакции, включая ошибочные попытки."""
    source = request.client.host if request.client else "unknown"
    origin = f"bot:{bot_source}" if bot_source else f"ip:{source}"
    limits = [(f"{operation}:{origin}", 60)]
    if account:
        limits.append((f"{operation}:account:{account}", 5))
    engine = request.app.state.platform if platform else request.app.state.attempts
    take = text("SELECT public.take_platform_attempt(:bucket)" if platform
                else "SELECT public.take_auth_attempt(:bucket)")
    with engine.begin() as conn:
        for key, maximum in limits:
            count = conn.scalar(take, {"bucket": digest(key)})
            if count > maximum:
                break
    if count > maximum:
        if operation in ("account-send", "guest-send", "bot-link") and account and ":+" in account:
            raise Failure(429, "sms_limit")
        raise Failure(429, "too_many_attempts")
