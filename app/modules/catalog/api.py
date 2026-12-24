from uuid import UUID

from fastapi import APIRouter, Depends, Header

from app.modules.access.api import Principal, catalog_reader, owner_only, private
from app.modules.catalog import commands, schemas
from app.modules.catalog.models import Branch, Offering, Service, Staff
from app.modules.catalog.queries import catalog_rows, detail
from app.modules.companies.api import Error, Tenant, tenant_context

errors = {status: {"model": Error} for status in (404, 422)}
public = APIRouter(prefix="/api/v1/public", tags=["catalog"], responses=errors)
business = APIRouter(
    prefix="/api/v1/business", tags=["business catalog"], dependencies=[Depends(private)],
    responses={**errors, **{status: {"model": Error} for status in (401, 403, 409)}},
)


@public.get("/branches", response_model=list[schemas.BranchPublic])
def branches(service_id: UUID | None = None, tenant: Tenant = Depends(tenant_context)):
    return catalog_rows(tenant, Branch, public=True, service_id=service_id)


@public.get("/staff", response_model=list[schemas.StaffPublic])
def staff(branch_id: UUID | None = None, service_id: UUID | None = None,
          tenant: Tenant = Depends(tenant_context)):
    return catalog_rows(tenant, Staff, public=True, branch_id=branch_id, service_id=service_id)


@public.get("/services", response_model=list[schemas.ServicePublic])
def services(branch_id: UUID | None = None, staff_id: UUID | None = None,
             tenant: Tenant = Depends(tenant_context)):
    return catalog_rows(tenant, Service, public=True, branch_id=branch_id, staff_id=staff_id)


@public.get("/offerings", response_model=list[schemas.OfferingPublic])
def offerings(branch_id: UUID | None = None, service_id: UUID | None = None,
              staff_id: UUID | None = None, tenant: Tenant = Depends(tenant_context)):
    return catalog_rows(tenant, Offering, public=True, branch_id=branch_id,
                        service_id=service_id, staff_id=staff_id)


@business.get("/branches", response_model=list[schemas.BranchView])
def owner_branches(service_id: UUID | None = None, owner: Principal = Depends(catalog_reader)):
    return catalog_rows(owner.tenant, Branch, scope=owner.branches, service_id=service_id)


@business.get("/staff", response_model=list[schemas.StaffView])
def owner_staff(branch_id: UUID | None = None, service_id: UUID | None = None,
                owner: Principal = Depends(catalog_reader)):
    return catalog_rows(owner.tenant, Staff, scope=owner.branches, branch_id=branch_id, service_id=service_id)


@business.get("/services", response_model=list[schemas.ServiceView])
def owner_services(branch_id: UUID | None = None, staff_id: UUID | None = None,
                   owner: Principal = Depends(catalog_reader)):
    return catalog_rows(owner.tenant, Service, scope=owner.branches, branch_id=branch_id, staff_id=staff_id)


@business.get("/offerings", response_model=list[schemas.OfferingView])
def owner_offerings(branch_id: UUID | None = None, service_id: UUID | None = None,
                    staff_id: UUID | None = None, owner: Principal = Depends(catalog_reader)):
    return catalog_rows(owner.tenant, Offering, scope=owner.branches, branch_id=branch_id,
                        service_id=service_id, staff_id=staff_id)


def register_resource(path, model, create_schema, patch_schema, owner_view, public_view):
    """Единый контракт для четырёх ресурсов. Схемы входа и ответа различаются."""
    item_path = path + "/{item_id}"

    @public.get(item_path, response_model=public_view)
    def public_item(item_id: UUID, tenant: Tenant = Depends(tenant_context)):
        return detail(tenant, model, item_id, public=True)

    @business.get(item_path, response_model=owner_view)
    def owner_item(item_id: UUID, owner: Principal = Depends(catalog_reader)):
        return detail(owner.tenant, model, item_id, scope=owner.branches)

    @business.post(path, status_code=201, response_model=owner_view)
    def create_item(body: create_schema, owner: Principal = Depends(owner_only),
                    idempotency_key: UUID | None = Header(default=None)):
        return commands.create(owner, model, body, idempotency_key)

    @business.patch(item_path, response_model=owner_view)
    def update_item(item_id: UUID, body: patch_schema, owner: Principal = Depends(owner_only)):
        return commands.change(owner, model, item_id, body.model_dump(exclude_unset=True))

    @business.delete(item_path, status_code=204)
    def archive_item(item_id: UUID, owner: Principal = Depends(owner_only)) -> None:
        commands.change(owner, model, item_id, {"active": False})


register_resource("/branches", Branch, schemas.BranchCreate, schemas.BranchPatch,
                  schemas.BranchView, schemas.BranchPublic)
register_resource("/staff", Staff, schemas.StaffCreate, schemas.StaffPatch,
                  schemas.StaffView, schemas.StaffPublic)
register_resource("/services", Service, schemas.ServiceCreate, schemas.ServicePatch,
                  schemas.ServiceView, schemas.ServicePublic)
register_resource("/offerings", Offering, schemas.OfferingCreate, schemas.OfferingPatch,
                  schemas.OfferingView, schemas.OfferingPublic)
