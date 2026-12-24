import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import AwareDatetime, BeforeValidator

from app.modules.access.api import Principal, current_user, owner_only, event, private
from app.modules.calendar import service
from app.modules.calendar.schemas import ExceptionInput, ExceptionView, Schedule, ScheduleInput, Slot
from app.modules.companies.api import Error, Tenant, tenant_context

business = APIRouter(
    prefix="/api/v1/business/staff/{staff_id}", tags=["business calendar"],
    dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (401, 403, 404, 409, 422)},
)
public = APIRouter(prefix="/api/v1/public", tags=["calendar"],
                   responses={code: {"model": Error} for code in (404, 422)})


def require_offset(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
        raise ValueError("Expected RFC 3339 timestamp with offset")
    return value


Instant = Annotated[AwareDatetime, BeforeValidator(require_offset)]


@business.get("/schedule")
def schedule(staff_id: UUID, user: Principal = Depends(current_user)) -> Schedule:
    return service.get_schedule(user.tenant, staff_id, user.schedule_scope(staff_id))


@business.put("/schedule")
def replace_schedule(staff_id: UUID, body: ScheduleInput,
                     owner: Principal = Depends(owner_only)) -> Schedule:
    result, changed = service.replace_shifts(owner, staff_id, body.shifts)
    if changed:
        event(owner.tenant, owner.member, f"calendar.schedule.{staff_id}")
    return result


@business.put("/branches/{branch_id}/schedule", summary="Замена регулярных смен одного филиала")
def replace_branch_schedule(staff_id: UUID, branch_id: UUID, body: ScheduleInput,
                            user: Principal = Depends(current_user)) -> Schedule:
    """Владелец или менеджер назначенного филиала. Все смены должны относиться
    к филиалу из пути. Пустой список очищает его смены. Повтор без изменений
    не создаёт событие. При конфликте с другим филиалом или визитом возвращается 409.
    """
    result, changed = service.replace_shifts(user, staff_id, body.shifts, branch_id=branch_id)
    if changed:
        event(user.tenant, user.member, f"calendar.schedule.{staff_id}.{branch_id}")
    return result


@business.post("/exceptions", status_code=201)
def add_exception(staff_id: UUID, body: ExceptionInput, user: Principal = Depends(current_user),
                  idempotency_key: UUID | None = Header(default=None)) -> ExceptionView:
    result, changed = service.put_exception(user, staff_id, body, key=idempotency_key)
    if changed:
        event(user.tenant, user.member, f"calendar.exception.created.{result.id}")
    return result


@business.put("/exceptions/{exception_id}")
def edit_exception(staff_id: UUID, exception_id: UUID, body: ExceptionInput,
                   user: Principal = Depends(current_user)) -> ExceptionView:
    result, changed = service.put_exception(user, staff_id, body, exception_id=exception_id)
    if changed:
        event(user.tenant, user.member, f"calendar.exception.updated.{exception_id}")
    return result


@business.delete("/exceptions/{exception_id}", status_code=204)
def delete_exception(staff_id: UUID, exception_id: UUID, user: Principal = Depends(current_user)) -> None:
    service.remove_exception(user, staff_id, exception_id)
    event(user.tenant, user.member, f"calendar.exception.deleted.{exception_id}")


@public.get("/slots", summary="Свободные интервалы без резервирования", dependencies=[Depends(private)])
def slots(branch_id: UUID, staff_id: UUID, service_id: UUID,
          starts_at: Instant, ends_at: Instant,
          tenant: Tenant = Depends(tenant_context)) -> list[Slot]:
    return service.available_slots(tenant, branch_id, staff_id, service_id, starts_at, ends_at)
