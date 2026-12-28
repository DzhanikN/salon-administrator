"""Одно актуальное предупреждение на компанию. Продление использует тот же lock."""

from datetime import timedelta
from uuid import uuid5

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.access.models import Member
from app.modules.access.security import clock
from app.modules.bookings.worker import resolve
from app.modules.companies.api import bind_company
from app.modules.delivery.queue import enqueue_alert
from app.modules.delivery.models import RecoveryBoundary
from app.modules.subscriptions.models import outbox
from app.modules.subscriptions.service import lock_subscription, status


def pending(db, cid, slug, delivery):
    tenant = bind_company(db, cid)
    lock_subscription(tenant)
    now = clock(db)
    row = db.execute(select(outbox).where(
        outbox.c.company_id == cid, ~outbox.c.cancelled,
        outbox.c.due_at <= now, outbox.c.ends_at > now,
        ~select(RecoveryBoundary.id).where(RecoveryBoundary.restored_at >= outbox.c.due_at).exists(),
    ).order_by(outbox.c.due_at.desc()).limit(1)).first()
    if not row:
        return
    deadline = row.ends_at - timedelta(days=1 if row.days == 7 else 0)
    if deadline <= now or status(tenant, now).access_until != row.ends_at:
        return
    owner = db.scalar(select(Member.email).where(
        Member.company_id == cid, Member.role == "owner", Member.active,
    ).with_for_update(read=True))
    if owner:
        end = row.ends_at.astimezone(now.tzinfo).isoformat()
        key = uuid5(cid, f"subscription:{end}:{row.days}")
        return key, owner, f"{slug}.{delivery.base}", end, deadline


def run(engine, delivery, slug):
    if "email" not in delivery.providers:
        return
    with Session(engine) as db, db.begin():
        cid = resolve(db, slug)
        if cid:
            alert = pending(db, cid, slug, delivery)
            if alert:
                enqueue_alert(db, delivery, cid, *alert)
