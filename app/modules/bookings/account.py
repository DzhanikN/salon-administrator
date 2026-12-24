"""Визиты кабинета. Гостевой Bearer и сессия персонала здесь не используются."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response

from app.modules.access.api import host, private, tenant_db
from app.modules.access.schemas import Body
from app.modules.access.security import failure_response, throttle
from app.modules.bookings import service
from app.modules.bookings.api import Command, command_key, modification, tagged, versions
from app.modules.bookings.state import Create, Reschedule, View
from app.modules.clients.account import PREFIX, contact_of, current, writable
from app.modules.clients.api import Code, Ticket, send_code
from app.modules.clients.models import AccountSession
from app.modules.companies.api import Error, Tenant

router = APIRouter(
    prefix=PREFIX + "/appointments", tags=["client"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 401, 403, 404, 409, 422, 429, 503)},
)


class Page(Body):
    items: list[View]
    next_offset: int | None


@router.get("")
def visits(period: Literal["future", "past"] = "future",
           limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=2147483647),
           session: AccountSession = Depends(current), tenant: Tenant = tenant_db) -> Page:
    """Только связанные визиты. Граница по началу, будущие по возрастанию, прошлые по убыванию."""
    items = service.account_visits(tenant, session, period, limit + 1, offset)
    return Page(items=items[:limit], next_offset=offset + limit if len(items) > limit else None)


@router.get("/{visit_id}")
def card(visit_id: UUID, response: Response, session: AccountSession = Depends(current),
         tenant: Tenant = tenant_db) -> View:
    """Свой связанный визит и ETag. Для остальных ID — 404."""
    return tagged(response, service.get(tenant, session, visit_id))


@router.post("", status_code=201)
def create(body: Create, response: Response, session: AccountSession = Depends(writable),
           tenant: Tenant = tenant_db, key: UUID = Depends(command_key)) -> View:
    """Запись в свой кабинет. Повтор с тем же ключом и телом возвращает исходный ответ."""
    view = service.create(tenant, session, body, key)
    response.headers["Location"] = f"{PREFIX}/appointments/{view.id}"
    return tagged(response, view)


@router.post("/{visit_id}/cancel", response_model=View, responses=versions)
def cancel(session: AccountSession = Depends(writable), command: Command = Depends(modification)):
    """Отмена по D14. Повтор учитывает ключ, ID и If-Match."""
    return command.execute(session, "cancel")


@router.post("/{visit_id}/reschedule", response_model=View, responses=versions)
def move(body: Reschedule, session: AccountSession = Depends(writable),
         command: Command = Depends(modification)):
    """Перенос по D14. Повтор учитывает ключ, ID, If-Match и время."""
    return command.execute(session, "reschedule", body)


@router.post("/{visit_id}/claim/challenges", status_code=202)
def challenge(visit_id: UUID, request: Request, tasks: BackgroundTasks,
              session: AccountSession = Depends(writable), tenant: Tenant = tenant_db) -> Ticket:
    """Новый код для одного гостевого визита заменяет предыдущий. Чужой ID — 404."""
    service.claimable(tenant, session, visit_id)
    contact = contact_of(tenant, session)
    throttle(request, "account-send", f"{host(request)}:{contact}")
    return send_code(request, tasks, tenant, contact, f"claim:{visit_id}")


@router.post("/{visit_id}/claim", status_code=204)
def claim(visit_id: UUID, request: Request, body: Code,
          session: AccountSession = Depends(writable), tenant: Tenant = tenant_db):
    """Однократная привязка. Неверный код — 400, уже связанный или чужой визит — 404."""
    throttle(request, "account-verify")
    error = service.link_guest_visit(tenant, session, visit_id, body, request.app.state.guest_key)
    if error:
        return failure_response(request, error)
