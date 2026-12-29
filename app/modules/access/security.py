import hashlib
import secrets
from datetime import datetime, timezone

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.modules.companies.api import Error, FieldError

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
    error = Error(code=exc.code, message=message, request_id=request.state.request_id)
    headers = {"Cache-Control": "no-store"}
    if exc.status == 503:
        headers["Retry-After"] = "1"
    return JSONResponse(error.model_dump(mode="json", exclude_none=True), status_code=exc.status, headers=headers)


_REASONS = {
    "missing": "required", "literal_error": "invalid_choice", "enum": "invalid_choice",
    "greater_than_equal": "out_of_range", "less_than_equal": "out_of_range",
    "greater_than": "out_of_range", "less_than": "out_of_range",
    "too_long": "out_of_range", "too_short": "out_of_range",
    "string_too_long": "out_of_range", "string_too_short": "out_of_range",
    "uuid_parsing": "invalid_format", "int_parsing": "invalid_format",
    "datetime_parsing": "invalid_format", "invalid_range": "invalid_range",
}


def field_errors(request: Request, exc: RequestValidationError) -> list[FieldError]:
    # Пути строим только из схемы маршрута. Ключи словарей, индексы и лишние поля не отражаем.
    route = getattr(request.scope.get("route"), "dependant", None)
    if route is None:
        return []
    known = {(source, field.alias) for source in ("query", "path")
             for field in getattr(route, source + "_params")}
    for body in route.body_params:
        for name, field in getattr(body.field_info.annotation, "model_fields", {}).items():
            known.add(("body", field.alias or name))
    paths = {key: ".".join(key) for key in known}
    details = {}
    for error in exc.errors():
        loc = tuple(error.get("loc", ())[:2])
        if error["type"] == "extra_forbidden" or loc not in paths:
            continue
        details.setdefault(loc, FieldError(field=paths[loc], reason=_REASONS.get(error["type"], "invalid")))
    return list(details.values())


async def invalid_input(request: Request, exc: RequestValidationError) -> JSONResponse:
    error = Error(code="invalid_input", message="Запрос отклонён", request_id=request.state.request_id,
                  details=field_errors(request, exc))
    return JSONResponse(error.model_dump(mode="json"), status_code=422,
                        headers={"Cache-Control": "no-store"})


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
