import re
from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.modules.access.api import Principal, current_user, bearer, private, tenant_db
from app.modules.access.security import Failure, failure_response
from app.modules.bookings import service
from app.modules.bookings.state import Create, ManagerView, ManualCreate, Reschedule, StaffView, Start, View, VisitStatus
from app.modules.clients.api import authenticate
from app.modules.clients.models import AccountSession, Guest
from app.modules.companies.api import Error, Tenant

router = APIRouter(
    prefix="/api/v1", tags=["appointments"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 401, 403, 404, 409, 422, 503)},
)


def guest_session(credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
                  tenant: Tenant = tenant_db) -> Guest:
    if not credentials:
        raise Failure(401, "invalid_session")
    return authenticate(tenant, credentials.credentials)


def command_key(idempotency_key: UUID | None = Header(None)) -> UUID:
    if idempotency_key is None:
        raise Failure(400, "missing_key")
    return idempotency_key


def tagged(response: Response, view: View) -> View:
    response.headers["ETag"] = f'"{view.version}"'
    return view


@router.post("/appointments", status_code=201)
def create(body: Create, response: Response, tenant: Tenant = tenant_db,
           guest: Guest = Depends(guest_session), key: UUID = Depends(command_key)) -> View:
    """Имя клиента необязательно и не входит в гостевой ответ."""
    view = service.create(tenant, guest, body, key)
    response.headers["Location"] = f"/api/v1/appointments/{view.id}"
    return tagged(response, view)


@router.get("/appointments/{visit_id}")
def get(visit_id: UUID, response: Response, tenant: Tenant = tenant_db,
        guest: Guest = Depends(guest_session)) -> View:
    return tagged(response, service.get(tenant, guest, visit_id))


@router.post("/business/appointments", status_code=201)
def create_manual(body: ManualCreate, response: Response, user: Principal = Depends(current_user),
                  key: UUID = Depends(command_key)) -> View:
    """Владелец или менеджер своего филиала. Без OTP, сразу confirmed.

    Нужен Idempotency-Key (UUID). Повтор возвращает исходный визит в текущей области
    доступа. 403 при запрете роли или истечении пробы, 404 вне области, 409 при
    занятом времени или изменении тела повтора.
    """
    view = service.create_manual(user, body, key)
    response.headers["Location"] = f"/api/v1/business/appointments/{view.id}"
    return tagged(response, view)


class BusinessPage(BaseModel):
    items: list[ManagerView | StaffView]
    next_offset: int | None


@router.get("/business/appointments")
def visits(branch_id: UUID | None = None, staff_id: UUID | None = None,
           status: VisitStatus | None = None,
           from_: Start | None = Query(None, alias="from"), to: Start | None = None,
           limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=2147483647),
           user: Principal = Depends(current_user)) -> BusinessPage:
    """Владелец видит компанию, менеджер — свои филиалы. Оба видят имя, контакт
    и признак проверки. Мастер видит только имя клиента в своих визитах.
    Пересечение с [from, to), каждая граница необязательна, RFC 3339 со смещением.
    Порядок по starts_at, id. Статус учитывает срок резерва. На последней странице next_offset=null.
    """
    if from_ is not None and to is not None and from_ >= to:
        raise RequestValidationError([{"loc": ("query", "to"), "type": "invalid_range"}])
    items = service.business_visits(user, branch_id=branch_id, staff_id=staff_id,
                                    status=status, start=from_, end=to, limit=limit + 1, offset=offset)
    return BusinessPage(items=items[:limit], next_offset=offset + limit if len(items) > limit else None)


@router.get("/business/appointments/{visit_id}")
def visit(visit_id: UUID, response: Response,
          user: Principal = Depends(current_user)) -> ManagerView | StaffView:
    """Визит с ETag. Имя доступно в пределах прав на визит, контакт и признак
    проверки — только владельцу и менеджеру назначенного филиала.
    """
    return tagged(response, service.business_visits(user, visit_id=visit_id)[0])


@dataclass
class Command:
    request: Request
    response: Response
    tenant: Tenant
    visit_id: UUID
    version: int
    key: UUID

    def execute(self, actor: Guest | AccountSession | Principal, operation: str, body: Reschedule | None = None):
        view = service.change(self.tenant, actor, self.visit_id, self.version, self.key,
                              operation, body)
        if view is None:
            return failure_response(self.request, Failure(409, "appointment_expired"))
        return tagged(self.response, view)


def modification(request: Request, response: Response, visit_id: UUID,
                 if_match: str | None = Header(None), key: UUID = Depends(command_key),
                 tenant: Tenant = tenant_db) -> Command:
    if if_match is None:
        raise Failure(428, "missing_version")
    if not re.fullmatch(r'"[1-9][0-9]{0,9}"', if_match):
        raise Failure(400, "invalid_version")
    return Command(request, response, tenant, visit_id, int(if_match[1:-1]), key)


versions = {code: {"model": Error} for code in (412, 428)}


@router.post("/business/appointments/{visit_id}/confirm", response_model=View, responses=versions,
             description="Владелец или менеджер своего филиала.")
def business_confirm(user: Principal = Depends(current_user),
                  command: Command = Depends(modification)):
    return command.execute(user, "confirm")


@router.post("/business/appointments/{visit_id}/cancel", response_model=View, responses=versions,
             description="Владелец или менеджер своего филиала до начала визита.")
def business_cancel(user: Principal = Depends(current_user),
                 command: Command = Depends(modification)):
    return command.execute(user, "cancel")


@router.post("/business/appointments/{visit_id}/reschedule", response_model=View, responses=versions,
             description="Владелец или менеджер своего филиала до начала визита.")
def business_reschedule(body: Reschedule, user: Principal = Depends(current_user),
                     command: Command = Depends(modification)):
    return command.execute(user, "reschedule", body)


@router.post("/business/appointments/{visit_id}/complete", response_model=View, responses=versions,
             description="Персонал в пределах доступа с окончания подтверждённого визита.")
def business_complete(user: Principal = Depends(current_user),
                   command: Command = Depends(modification)):
    return command.execute(user, "complete")


@router.post("/business/appointments/{visit_id}/no-show", response_model=View, responses=versions,
             description="Персонал в пределах доступа с начала подтверждённого визита.")
def business_no_show(user: Principal = Depends(current_user),
                  command: Command = Depends(modification)):
    return command.execute(user, "no_show")


@router.post("/appointments/{visit_id}/cancel", response_model=View, responses=versions)
def guest_cancel(guest: Guest = Depends(guest_session),
                 command: Command = Depends(modification)):
    return command.execute(guest, "cancel")


@router.post("/appointments/{visit_id}/reschedule", response_model=View, responses=versions)
def guest_reschedule(body: Reschedule, guest: Guest = Depends(guest_session),
                     command: Command = Depends(modification)):
    return command.execute(guest, "reschedule", body)
