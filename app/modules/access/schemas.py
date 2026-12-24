from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr, field_validator

from app.core.domains import normalize_slug
from app.modules.companies.api import Profile


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class Address(Body):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def normalized(cls, email: str) -> str:
        return email.casefold()


class Credentials(Address):
    password: SecretStr = Field(min_length=1, max_length=256)


class SetPassword(Body):
    token: SecretStr = Field(min_length=43, max_length=43)
    password: SecretStr = Field(min_length=15, max_length=256)


def check_zone(zone: str) -> str:
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Invalid timezone") from None
    return zone


class Register(SetPassword):
    slug: str
    name: str = Field(min_length=1, max_length=150, pattern=r"\S")
    timezone: str = Field(max_length=100)
    plan: str = Field(default="default", min_length=1, max_length=64)

    _slug = field_validator("slug")(normalize_slug)
    _zone = field_validator("timezone")(check_zone)


class RegistrationResult(BaseModel):
    company_id: UUID
    slug: str
    trial_start: datetime
    trial_end: datetime


class SessionResult(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime


class CurrentUser(BaseModel):
    id: UUID
    company_id: UUID
    email: str
    role: str
    staff_id: UUID | None
    branch_ids: list[UUID] | None


class OwnerUser(CurrentUser):
    trial_start: datetime
    trial_end: datetime
    trial_active: bool


class SettingsView(Profile):
    manual_confirmation: bool
    slot_step_minutes: int
    client_cutoff_minutes: int


class SettingsPatch(Body):
    client_cutoff_minutes: int | None = Field(default=None, strict=True, ge=0, le=2147483647)
    slot_step_minutes: int | None = Field(default=None, strict=True, ge=1, le=1440)
    name: str | None = Field(default=None, min_length=1, max_length=150, pattern=r"\S")
    timezone: str | None = Field(default=None, max_length=100)
    manual_confirmation: bool | None = None
    public_email: EmailStr | None = None
    public_phone: str | None = Field(default=None, max_length=40)
    logo_url: str | None = Field(default=None, pattern=r"^https://[^\s]+$", max_length=2048)
    primary_color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")
    secondary_color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")

    _zone = field_validator("timezone")(lambda v: check_zone(v) if v is not None else v)
