import re
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.security import HTTPAuthorizationCredentials

from app.modules.access.api import Owner, authenticated, bearer, private, tenant_db
from app.modules.access.security import Failure, failure_response
from app.modules.bookings import service
from app.modules.bookings.state import Create, View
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


@router.post("/business/appointments/{visit_id}/confirm", response_model=View,
             responses={code: {"model": Error} for code in (412, 428)})
def confirm(request: Request, response: Response, visit_id: UUID, if_match: str | None = Header(None),
            owner: Owner = Depends(authenticated), key: UUID = Depends(command_key)):
    if if_match is None:
        raise Failure(428, "missing_version")
    if not re.fullmatch(r'"[1-9][0-9]{0,9}"', if_match):
        raise Failure(400, "invalid_version")
    view = service.confirm(owner, visit_id, int(if_match[1:-1]), key)
    if view is None:
        return failure_response(request, Failure(409, "appointment_expired"))
    return tagged(response, view)
