"""Один проход обработки истёкших резервов активной компании."""

import argparse

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import WorkerSettings
from app.core.database import build_engine
from app.core.domains import normalize_slug
from app.modules.access.security import clock
from app.modules.bookings.models import Appointment
from app.modules.bookings.service import release
from app.modules.companies.api import bind_company


def resolve(db, slug):
    return db.scalar(text("SELECT public.resolve_company(:slug)"), {"slug": slug})


def run(engine, slug: str, limit=100) -> int:
    slug = normalize_slug(slug)
    with Session(engine) as db, db.begin():
        cid = resolve(db, slug)
        if not cid:
            return 0
        bind_company(db, cid)
        due = db.execute(select(Appointment.id, Appointment.version).where(
            Appointment.company_id == cid, Appointment.status == "pending",
            Appointment.confirmation_deadline <= clock(db),
        ).order_by(Appointment.confirmation_deadline, Appointment.id).limit(limit)).all()
    count = 0
    for visit_id, version in due:
        with Session(engine) as db, db.begin():
            if resolve(db, slug) != cid:
                break
            count += release(bind_company(db, cid), visit_id, version)
    return count


if __name__ == "__main__":
    from app.core.observability import configure_logging
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    engine = build_engine(WorkerSettings())
    try:
        run(engine, parser.parse_args().slug)
    finally:
        engine.dispose()
