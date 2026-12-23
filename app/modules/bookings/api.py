import re
from dataclasses import dataclass
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.modules.access.api import Owner, authenticated, bearer, private, tenant_db
from app.modules.access.security import Failure, failure_response
from app.modules.bookings import service
from app.modules.bookings.state import Create, Reschedule, View
from app.modules.clients.api import authenticate
from app.modules.clients.models import Guest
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
    view = service.create(tenant, guest, body, key)
    response.headers["Location"] = f"/api/v1/appointments/{view.id}"
    return tagged(response, view)


@router.get("/appointments/{visit_id}")
def get(visit_id: UUID, response: Response, tenant: Tenant = tenant_db,
        guest: Guest = Depends(guest_session)) -> View:
    return tagged(response, service.get(tenant, guest, visit_id))


@dataclass
class Command:
    request: Request
    response: Response
    tenant: Tenant
    visit_id: UUID
    version: int
    key: UUID

    def execute(self, actor: Guest | Owner, operation: str, body: Reschedule | None = None):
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


@router.post("/business/appointments/{visit_id}/confirm", response_model=View, responses=versions)
def owner_confirm(owner: Owner = Depends(authenticated),
                  command: Command = Depends(modification)):
    return command.execute(owner, "confirm")


@router.post("/business/appointments/{visit_id}/cancel", response_model=View, responses=versions)
def owner_cancel(owner: Owner = Depends(authenticated),
                 command: Command = Depends(modification)):
    return command.execute(owner, "cancel")


@router.post("/business/appointments/{visit_id}/reschedule", response_model=View, responses=versions)
def owner_reschedule(body: Reschedule, owner: Owner = Depends(authenticated),
                     command: Command = Depends(modification)):
    return command.execute(owner, "reschedule", body)


@router.post("/business/appointments/{visit_id}/complete", response_model=View, responses=versions)
def owner_complete(owner: Owner = Depends(authenticated),
                   command: Command = Depends(modification)):
    return command.execute(owner, "complete")


@router.post("/business/appointments/{visit_id}/no-show", response_model=View, responses=versions)
def owner_no_show(owner: Owner = Depends(authenticated),
                  command: Command = Depends(modification)):
    return command.execute(owner, "no_show")


@router.post("/appointments/{visit_id}/cancel", response_model=View, responses=versions)
def guest_cancel(guest: Guest = Depends(guest_session),
                 command: Command = Depends(modification)):
    return command.execute(guest, "cancel")


@router.post("/appointments/{visit_id}/reschedule", response_model=View, responses=versions)
def guest_reschedule(body: Reschedule, guest: Guest = Depends(guest_session),
                     command: Command = Depends(modification)):
    return command.execute(guest, "reschedule", body)
