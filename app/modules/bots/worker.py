"""Один проход очереди личных ответов и уведомлений активной компании."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from datetime import timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import build_engine
from app.core.domains import normalize_slug
from app.modules.access.security import Failure, clock
from app.modules.bookings.models import Appointment, Outbox
from app.modules.bookings.worker import resolve
from app.modules.bots.adapters import Max, ProviderError, Telegram, Throttled, Transport
from app.modules.bots.models import Choice, Connection, Dialog, Policy, Reply
from app.modules.bots.notifications import DEFAULT, schedule
from app.modules.bots.service import Bots
from app.modules.bots.vault import Vault
from app.modules.catalog.models import Branch
from app.modules.companies.api import bind_company
from app.modules.companies.models import CompanyProfile

LEASE = timedelta(seconds=60)
LIMIT = 5
TITLES = {"created": "Запись подтверждена", "confirmed": "Запись подтверждена",
          "rescheduled": "Запись перенесена", "cancelled": "Запись отменена",
          "expired": "Срок резерва истёк"}


def claim(engine, slug, cid, connection_id=None):
    with Session(engine) as db, db.begin():
        if resolve(db, slug) != cid:
            return
        bind_company(db, cid)
        scope = [Reply.company_id == cid]
        if connection_id is not None:
            scope.append(Reply.connection_id == connection_id)
        now = clock(db)
        # После начала сетевой попытки сбой может означать потерю квитанции.
        db.execute(update(Reply).where(
            *scope, Reply.phase == "sending", Reply.due_at <= now
        ).values(phase="uncertain", error="lost_receipt", lease=None))
        job = db.scalar(select(Reply).where(
            *scope, Reply.phase.in_(("ready", "leased")), Reply.due_at <= now,
            ~Reply.sent, text("""(bot_reply.payload ? 'callback_id' OR NOT EXISTS (
                SELECT FROM bot_reply prev
                WHERE prev.company_id=bot_reply.company_id AND prev.connection_id=bot_reply.connection_id
                  AND prev.user_id=bot_reply.user_id AND prev.generation=bot_reply.generation
                  AND prev.id<bot_reply.id AND prev.phase IN ('ready','leased','sending')
                  AND NOT (prev.payload ? 'callback_id')))""")
        ).order_by(text("(payload ? 'callback_id') DESC"), Reply.due_at, Reply.id)
                        .limit(1).with_for_update(skip_locked=True))
        if job:
            job.phase, job.lease, job.due_at = "leased", uuid4(), now + LEASE
            return job.id, job.lease


def visit_message(db, job, dialog):
    cid = job.company_id
    if not dialog.client_id:
        return
    choice = db.get(Choice, (cid, dialog.client_id), with_for_update={"read": True})
    if not choice or (choice.consent, choice.connection_id, choice.user_id, choice.generation) != (
            job.consent, job.connection_id, job.user_id, job.generation):
        return
    visit = db.get(Appointment, (cid, job.appointment_id), with_for_update={"read": True})
    if (not visit or visit.source != "online" or visit.version != job.version
            or visit.account_id != dialog.client_id or visit.client_id != dialog.client_id):
        return
    event = db.scalar(select(Outbox.event).where(
        Outbox.company_id == cid, Outbox.appointment_id == visit.id, Outbox.version == visit.version))
    if not event:
        return
    action = event.removeprefix("appointment.")
    if job.hours:
        policy = db.get(Policy, cid, with_for_update={"read": True})
        hours = policy.hours if policy else DEFAULT
        now = clock(db)
        due = visit.starts_at - timedelta(hours=job.hours)
        if (visit.status != "confirmed" or not due <= now < visit.starts_at
                or job.hours not in hours or policy and policy.changed_at > due
                or any(n < job.hours and visit.starts_at - timedelta(hours=n) <= now for n in hours)):
            return
        title = "Напоминание о записи"
    else:
        if action != job.payload["action"] or action not in TITLES:
            return
        title = TITLES[action]
        if action in ("cancelled", "expired"):
            if visit.status != action:
                return
        elif visit.starts_at <= clock(db):
            return
        elif action == "rescheduled" and visit.status == "pending":
            if visit.confirmation_deadline <= clock(db):
                return
            title += ", ожидает подтверждения"
        elif visit.status != "confirmed":
            return
    branch = db.get(Branch, (cid, visit.branch_id))
    zone = ZoneInfo(branch.timezone or db.get(CompanyProfile, cid).timezone)
    return {"text": f"{title} · {branch.name}\n{visit.starts_at.astimezone(zone):%d.%m.%Y %H:%M %z}"}


def dispatch(db, bots, job):
    cid = job.company_id
    connection = db.get(Connection, job.connection_id, with_for_update={"read": True})
    if not connection or connection.company_id != cid:
        return False
    dialog = db.get(Dialog, (cid, job.connection_id, job.user_id), with_for_update={"read": True})
    if not dialog or dialog.generation != job.generation or dialog.state.get("chat") != job.chat_id:
        return False
    payload = visit_message(db, job, dialog) if job.appointment_id else job.payload
    if not payload:
        return False
    if "visit" in payload:
        key, version, status = payload["visit"]
        visit = db.get(Appointment, (cid, UUID(key)), with_for_update={"read": True})
        if (not visit or not dialog.client_id or visit.account_id != dialog.client_id
                or visit.client_id != dialog.client_id or visit.source != "online"
                or visit.version != version or visit.status != status
                or status == "pending" and visit.confirmation_deadline <= clock(db)):
            return False
    token, _ = bots.vault.get(connection.id, connection.secret_ref)
    adapter = bots.adapters[connection.channel]
    if isinstance(adapter, Transport):
        adapter = adapter.connected(connection.id)
    if "callback_id" in payload:
        adapter.answer(token, payload["callback_id"])
    else:
        adapter.reply(token, job.chat_id, payload["text"], payload.get("buttons", []))
    return True


def deliver(engine, bots, slug, cid, ticket):
    key, lease = ticket
    # Маркер попытки должен пережить откат транзакции с сетевым вызовом.
    for phase in ("leased", "sending"):
        with Session(engine) as db, db.begin():
            if resolve(db, slug) != cid:
                return
            bind_company(db, cid)
            job = db.scalar(select(Reply).where(
                Reply.company_id == cid, Reply.id == key, Reply.lease == lease,
                Reply.phase == phase).with_for_update())
            if not job or job.due_at <= clock(db):
                return
            if phase == "leased":
                job.phase, job.due_at = "sending", clock(db) + LEASE
                job.attempts += 1
                continue
            job.lease = job.error = None
            try:
                job.sent = dispatch(db, bots, job)
                job.phase = "sent" if job.sent else "cancelled"
            except Throttled as exc:
                job.attempts -= 1
                job.phase = "ready"
                job.due_at = clock(db) + timedelta(seconds=max(1, exc.retry_after))
            except (ProviderError, Failure, OSError, ValueError) as exc:
                unknown = isinstance(exc, OSError) or getattr(exc, "uncertain", False)
                delay = 5 if isinstance(exc, Failure) else getattr(exc, "retry_after", None)
                if unknown:
                    job.phase, job.error = "uncertain", "unknown_result"
                elif delay is not None and job.attempts < LIMIT:
                    job.phase, job.error = "ready", "temporary"
                    job.due_at = clock(db) + timedelta(seconds=max(delay, 2 ** job.attempts))
                else:
                    job.phase = "failed"
                    job.error = "exhausted" if delay is not None else "rejected"


def run(engine, slug, bots, limit=100):
    slug = normalize_slug(slug)
    with Session(engine) as db, db.begin():
        cid = resolve(db, slug)
        if not cid:
            return 0
        schedule(bind_company(db, cid))
        connections = db.scalars(select(Connection.id).where(Connection.company_id == cid)).all()
    count = 0
    budget = Lock()

    def drain(connection_id):
        nonlocal count
        while True:
            with budget:
                if count >= limit:
                    return
                ticket = claim(engine, slug, cid, connection_id)
                if not ticket:
                    return
                count += 1
            deliver(engine, bots, slug, cid, ticket)

    # В компании не больше одного подключения каждого канала.
    if len(connections) == 1:
        drain(connections[0])
    elif connections:
        with ThreadPoolExecutor(max_workers=len(connections)) as pool:
            list(pool.map(drain, connections))
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug")
    args = parser.parse_args()
    settings = Settings()
    if settings.app_env != "production" or not settings.bot_vault_dir or not settings.bot_vault_key:
        parser.error("Нужны production и настроенное хранилище ботов")
    vault = Vault(settings.bot_vault_dir, settings.bot_vault_key.get_secret_value())
    rates = build_engine(settings)
    bots = Bots(settings.base_domain, vault, {"telegram": Telegram(rates), "max": Max(rates)})
    engine = build_engine(settings)
    try:
        run(engine, args.slug, bots)
    finally:
        rates.dispose()
        engine.dispose()


if __name__ == "__main__":
    main()
