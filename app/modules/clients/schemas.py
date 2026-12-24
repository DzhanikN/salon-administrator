from pydantic import EmailStr, Field

from app.modules.access.schemas import Body


class ContactFields(Body):
    phone: str | None = Field(default=None, pattern=r"^\+[1-9][0-9]{7,14}$")
    email: EmailStr | None = None
