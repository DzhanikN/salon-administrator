import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import AwareDatetime, BeforeValidator

from app.modules.access.api import Owner, authenticated, event, private
from app.modules.calendar import service
from app.modules.calendar.schemas import ExceptionInput, ExceptionView, Schedule, ScheduleInput, Slot
from app.modules.companies.api import Error, Tenant, tenant_context

business = APIRouter(
    prefix="/api/v1/business/staff/{staff_id}", tags=["owner calendar"],
    dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (401, 404, 409, 422)},
)
public = APIRouter(prefix="/api/v1/public", tags=["calendar"],
                   responses={code: {"model": Error} for code in (404, 422)})


def require_offset(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
        raise ValueError("Expected RFC 3339 timestamp with offset")
    return value


Instant = Annotated[AwareDatetime, BeforeValidator(require_offset)]


@business.get("/schedule")
def schedule(staff_id: UUID, owner: Owner = Depends(authenticated)) -> Schedule:
    return service.get_schedule(owner.tenant, staff_id)


@business.put("/schedule")
def replace_schedule(staff_id: UUID, body: ScheduleInput,
                     owner: Owner = Depends(authenticated)) -> Schedule:
    result, changed = service.replace_shifts(owner.tenant, staff_id, body.shifts)
    if changed:
        event(owner.tenant, owner.member, f"calendar.schedule.{staff_id}")
    return result


@business.post("/exceptions", status_code=201)
def add_exception(staff_id: UUID, body: ExceptionInput, owner: Owner = Depends(authenticated),
                  idempotency_key: UUID | None = Header(default=None)) -> ExceptionView:
    result, changed = service.put_exception(owner.tenant, staff_id, body, key=idempotency_key)
    if changed:
        event(owner.tenant, owner.member, f"calendar.exception.created.{result.id}")
    return result


@business.put("/exceptions/{exception_id}")
def edit_exception(staff_id: UUID, exception_id: UUID, body: ExceptionInput,
                   owner: Owner = Depends(authenticated)) -> ExceptionView:
    result, changed = service.put_exception(owner.tenant, staff_id, body, exception_id=exception_id)
    if changed:
        event(owner.tenant, owner.member, f"calendar.exception.updated.{exception_id}")
    return result


@business.delete("/exceptions/{exception_id}", status_code=204)
def delete_exception(staff_id: UUID, exception_id: UUID, owner: Owner = Depends(authenticated)) -> None:
    service.remove_exception(owner.tenant, staff_id, exception_id)
    event(owner.tenant, owner.member, f"calendar.exception.deleted.{exception_id}")


@public.get("/slots", summary="Свободные интервалы без резервирования", dependencies=[Depends(private)])
def slots(branch_id: UUID, staff_id: UUID, service_id: UUID,
          starts_at: Instant, ends_at: Instant,
          tenant: Tenant = Depends(tenant_context)) -> list[Slot]:
    return service.available_slots(tenant, branch_id, staff_id, service_id, starts_at, ends_at)
