from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.companies.api import bind_company
from app.modules.companies.models import Company, CompanyProfile


class SlugTaken(Exception):
    pass


def available(db: Session, slug: str) -> bool:
    return db.scalar(text("SELECT public.slug_available(:slug)"), {"slug": slug})


def create_company(db: Session, slug: str, name: str, zone: str) -> UUID:
    company_id = uuid4()
    db.add(Company(id=company_id, slug=slug))
    try:
        db.flush()
    except IntegrityError as error:
        if error.orig.diag.constraint_name == "company_slug_key":
            raise SlugTaken from None
        raise
    bind_company(db, company_id)
    db.add(CompanyProfile(company_id=company_id, name=name, timezone=zone))
    db.flush()
    return company_id


def settings(db: Session, company_id: UUID, changes: dict | None = None) -> CompanyProfile:
    query = select(CompanyProfile).where(CompanyProfile.company_id == company_id)
    if changes:
        query = query.with_for_update()
    profile = db.scalars(query).one()
    for field, value in (changes or {}).items():
        setattr(profile, field, value)
    return profile
