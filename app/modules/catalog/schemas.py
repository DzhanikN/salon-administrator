from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, StrictBool, field_validator

from app.modules.access.schemas import check_zone

Money = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Minutes = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
Name = Annotated[str, Field(min_length=1, max_length=150)]
Description = Annotated[str, Field(max_length=4000)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class BranchPatch(Input):
    name: Name | None = None
    address: str | None = Field(default=None, min_length=1, max_length=500)
    phone: str | None = Field(default=None, max_length=40)
    email: EmailStr | None = None
    timezone: str | None = Field(default=None, max_length=100)
    active: StrictBool | None = None

    @field_validator("timezone")
    @classmethod
    def validate_zone(cls, value):
        return check_zone(value) if value is not None else None


class BranchCreate(BranchPatch):
    name: Name
    address: str = Field(min_length=1, max_length=500)
    active: StrictBool = True


class StaffPatch(Input):
    name: Name | None = None
    description: Description | None = None
    branch_ids: list[UUID] | None = None
    active: StrictBool | None = None

    @field_validator("branch_ids")
    @classmethod
    def unique_branches(cls, ids):
        if ids and len(ids) != len(set(ids)):
            raise ValueError("Duplicate branch")
        return ids


class StaffCreate(StaffPatch):
    name: Name
    branch_ids: list[UUID] = Field(default_factory=list)
    active: StrictBool = True


class ServicePatch(Input):
    name: Name | None = None
    description: Description | None = None
    base_price_kopecks: Money | None = None
    duration_minutes: Minutes | None = None
    active: StrictBool | None = None


class ServiceCreate(ServicePatch):
    name: Name
    base_price_kopecks: Money
    duration_minutes: Minutes
    active: StrictBool = True


class OfferingPatch(Input):
    price_override_kopecks: Money | None = None
    active: StrictBool | None = None


class OfferingCreate(OfferingPatch):
    branch_id: UUID
    staff_id: UUID
    service_id: UUID
    active: StrictBool = True


class BranchPublic(BaseModel):
    id: UUID
    name: str
    address: str
    phone: str | None
    email: str | None
    timezone: str


class BranchView(BranchPublic):
    active: bool
    inherits_timezone: bool


class StaffPublic(BaseModel):
    id: UUID
    name: str
    description: str | None
    branch_ids: list[UUID]


class StaffView(StaffPublic):
    active: bool


class ServicePublic(BaseModel):
    id: UUID
    name: str
    description: str | None
    duration_minutes: int


class ServiceView(ServicePublic):
    active: bool
    base_price_kopecks: int
    currency: Literal["RUB"] = "RUB"


class OfferingPublic(BaseModel):
    id: UUID
    branch_id: UUID
    staff_id: UUID
    service_id: UUID
    price_kopecks: int
    currency: Literal["RUB"] = "RUB"
    duration_minutes: int


class OfferingView(OfferingPublic):
    active: bool
    price_override_kopecks: int | None
