from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.core.domains import slug_from_host
from app.modules.companies.models import CompanyProfile

router = APIRouter(prefix="/api/v1/public", tags=["companies"])


class Profile(BaseModel):
    name: str
    logo_url: str | None
    primary_color: str | None
    secondary_color: str | None
    public_email: str | None
    public_phone: str | None
    timezone: str


class FieldError(BaseModel):
    field: str
    reason: Literal["required", "out_of_range", "invalid_format", "invalid_choice", "invalid_range", "invalid"]


class Error(BaseModel):
    code: str
    message: str
    request_id: UUID
    details: list[FieldError] | None = None


class CompanyNotFound(Exception):
    pass


async def not_found(request: Request, exc: CompanyNotFound) -> JSONResponse:
    error = Error(code="not_found", message="Профиль не найден", request_id=request.state.request_id)
    return JSONResponse(error.model_dump(mode="json", exclude_none=True), status_code=404)


@dataclass(frozen=True)
class Tenant:
    company_id: UUID
    session: Session


def bind_company(session: Session, company_id: UUID) -> Tenant:
    session.execute(
        text("SELECT set_config('app.company_id', :id, true)"),
        {"id": str(company_id)},
    )
    return Tenant(company_id, session)


def tenant_context(request: Request) -> Iterator[Tenant]:
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        raise CompanyNotFound
    try:
        slug = slug_from_host(hosts[0], request.app.state.base_domain)
    except ValueError:
        raise CompanyNotFound from None

    with Session(request.app.state.engine) as session, session.begin():
        company_id = session.scalar(
            text("SELECT public.resolve_company(:slug)"), {"slug": slug}
        )
        if company_id is None:
            raise CompanyNotFound
        try:
            yield bind_company(session, company_id)
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) in {"55P03", "40P01"}:
                from app.modules.access.security import Failure
                raise Failure(503, "retry") from None
            raise


@router.get("/profile", responses={404: {"model": Error}})
def public_profile(tenant: Tenant = Depends(tenant_context)) -> Profile:
    profile = tenant.session.scalar(
        select(CompanyProfile).where(CompanyProfile.company_id == tenant.company_id)
    )
    if profile is None:
        raise CompanyNotFound
    return Profile.model_validate(profile, from_attributes=True)
