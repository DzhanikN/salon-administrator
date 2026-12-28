import json
from contextlib import contextmanager
from typing import Literal
from uuid import UUID

from fastapi import BackgroundTasks, APIRouter, Depends, Header, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.orm import Session

from app.modules.access.api import bearer, current_user, owner_only, private
from app.modules.access.permissions import Principal
from app.modules.access.security import Failure, failure_response
from app.modules.clients.account import current, writable
from app.modules.bots.notifications import Intervals, Preferences, Selection, policy, preferences
from app.modules.clients.models import AccountSession
from app.modules.bots.flow import unlink
from app.modules.bots.adapters import ProviderError
from app.modules.bots.service import Bots, HOOK
from app.modules.companies.api import Error, Tenant, tenant_context

Channel = Literal["telegram", "max"]
router = APIRouter(tags=["bots"], dependencies=[Depends(private)],
                   responses={code: {"model": Error} for code in
                              (400, 401, 403, 404, 409, 413, 422, 429, 502, 503)})
PATH = "/api/v1/business/bots/{channel}"


class Token(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr = Field(min_length=1, max_length=1024)


class Rotation(Token):
    id: UUID
    version: int = Field(ge=1)


class Info(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    channel: Channel
    bot_id: int
    version: int


def configured(request: Request) -> Bots:
    if request.app.state.bots is None:
        raise Failure(503, "bots_unavailable")
    return request.app.state.bots


def provider_error(request: Request, exc: ProviderError):
    if exc.retry_after is None:
        return failure_response(request, Failure(502, "provider_error"))
    response = failure_response(request, Failure(429, "provider_limit"))
    response.headers["Retry-After"] = str(max(1, exc.retry_after))
    return response


@router.put(PATH)
def connect(request: Request, channel: Channel, body: Token,
            credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> Info:
    # Сначала фиксируем адрес и секрет. Повтор после обрыва продолжает
    # установку с тем же адресом, даже если провайдер уже принял запрос.
    tenant_scope = contextmanager(tenant_context)
    with tenant_scope(request) as tenant:
        user = owner_only(current_user(request, credentials, tenant))
        bots = configured(request)
        key = bots.reserve(user, channel, body.token.get_secret_value())
    with tenant_scope(request) as tenant:
        user = owner_only(current_user(request, credentials, tenant))
        return Info.model_validate(bots.manage(user, channel, "connect", key=key))


@router.get(PATH)
def details(request: Request, channel: Channel, user: Principal = Depends(owner_only)) -> Info:
    row = configured(request).find(user, channel)
    if not row:
        raise Failure(404, "not_found")
    return Info.model_validate(row)


@router.post(PATH + "/check")
def check(request: Request, channel: Channel, user: Principal = Depends(owner_only)) -> Info:
    return Info.model_validate(configured(request).manage(user, channel, "check"))


@router.post(PATH + "/rotate")
def rotate(request: Request, channel: Channel, body: Rotation,
           user: Principal = Depends(owner_only)) -> Info:
    return Info.model_validate(configured(request).manage(
        user, channel, "rotate", key=body.id, version=body.version,
        replacement=body.token.get_secret_value()))


@router.delete(PATH, status_code=204)
def disconnect(request: Request, channel: Channel, id: UUID, version: int, local_only: bool = False,
               user: Principal = Depends(owner_only)) -> None:
    configured(request).manage(user, channel, "disconnect", key=id, version=version,
                               local_only=local_only)


def verified(request: Request, key: UUID):
    bots = configured(request)
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or hosts[0].lower() not in (bots.host, bots.host + ":443"):
        raise Failure(404, "not_found")
    if request.app.state.production and request.url.scheme != "https":
        raise Failure(404, "not_found")
    with Session(request.app.state.engine) as db:
        row = bots.authenticate(db, key, request.headers)
        request.state.bot_verified = (row.company_id, row.id, row.channel, row.version, row.secret_ref)
    return bots


def persist(request, bots, key, raw, tasks):
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise Failure(400, "invalid_event") from None
    with Session(request.app.state.engine) as db, db.begin():
        row = bots.authenticate(db, key, request.headers, request.state.bot_verified)
        bots.receive(db, row, data, request, tasks)


@router.post(HOOK + "/{key}", openapi_extra={"requestBody": {
    "required": True, "content": {"application/json": {"schema": {"type": "object"}}}
}})
async def webhook(request: Request, tasks: BackgroundTasks, key: UUID, bots: Bots = Depends(verified),
                  x_telegram_bot_api_secret_token: str | None = Header(None),
                  x_max_bot_api_secret: str | None = Header(None)) -> dict[str, bool]:
    """Личные сообщения и callback Telegram/MAX. Повтор события не создаёт новый ответ.

    После проверки секрета квитанция, диалог, визит и очередь ответов фиксируются вместе.
    """
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 1_048_576:
            raise Failure(413, "event_too_large")
        raw.extend(chunk)
    await run_in_threadpool(persist, request, bots, key, raw, tasks)
    return {"ok": True}


@router.delete("/api/v1/client/messengers/{channel}", status_code=204)
def revoke(channel: Channel, session: AccountSession = Depends(writable),
           tenant: Tenant = Depends(tenant_context, scope="function")) -> None:
    """Отвязать все свои аккаунты канала в компании. Повтор также возвращает 204."""
    unlink(tenant, session.client_id, channel)


@router.get("/api/v1/business/reminders")
def get_intervals(user: Principal = Depends(owner_only)) -> Intervals:
    """Только владелец. По умолчанию за 24 и 2 часа."""
    return policy(user)


@router.put("/api/v1/business/reminders")
def set_intervals(body: Intervals, user: Principal = Depends(owner_only)) -> Intervals:
    """Владелец заменяет интервалы. Пустой список отключает их. Повтор безопасен."""
    return policy(user, body)


@router.get("/api/v1/client/notifications")
def get_notifications(session: AccountSession = Depends(current),
                      tenant: Tenant = Depends(tenant_context, scope="function")) -> Preferences:
    """Выбранный диалог и доступные привязки своего кабинета."""
    return preferences(tenant, session.client_id)


@router.put("/api/v1/client/notifications")
def set_notifications(body: Selection, session: AccountSession = Depends(writable),
                      tenant: Tenant = Depends(tenant_context, scope="function")) -> Preferences:
    """Выбрать одну привязку или отключить (channel=null). Повтор безопасен.

    Требуются Origin и CSRF. При отсутствии или неоднозначности привязки — 409.
    """
    return preferences(tenant, session.client_id, body)
