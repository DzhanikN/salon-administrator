"""Один проход по очереди компании или регистрации до создания компании."""

import argparse
import hmac
from datetime import timedelta
from uuid import UUID

from cryptography.fernet import InvalidToken
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import WorkerSettings
from app.core.database import build_engine
from app.core.domains import normalize_slug, slug_from_host
from app.modules.access.models import Member, Registration
from app.modules.access.security import Failure, clock, digest
from app.modules.bookings.worker import resolve
from app.modules.bots.models import Dialog
from app.modules.clients.api import proof
from app.modules.clients.models import Challenge
from app.modules.companies.api import bind_company
from app.modules.delivery.limits import reserve_sms
from app.modules.delivery.models import Job
from app.modules.delivery.queue import Delivery
from app.modules.subscriptions.alerts import pending


def scope(db, cid, slug):
    if cid is None:
        db.execute(text("SET LOCAL app.delivery_registration = 'on'"))
    else:
        if slug and resolve(db, slug) != cid:
            return False
        bind_company(db, cid)
    return True


def current(db, job, message, delivery):
    """Проверка полномочия перед фиксацией попытки."""
    cid = job.company_id
    if job.kind == "subscription":
        try:
            slug = slug_from_host(message.host, delivery.base)
        except ValueError:
            return False
        return (resolve(db, slug) == cid and pending(db, cid, slug, delivery) ==
                (job.id, message.recipient, message.host,
                 message.token.get_secret_value(), job.expires_at))
    if job.kind == "otp":
        challenge = db.get(Challenge, (cid, job.id))
        if not challenge:
            return False
        if challenge.purpose.startswith("link:"):
            _, bot, user = challenge.purpose.split(":")
            dialog = db.get(Dialog, (cid, UUID(bot), int(user)), with_for_update={"read": True})
            if (not dialog or dialog.client_id or dialog.state.get("screen") != "code"
                    or dialog.state["data"].get("ticket") != str(job.id)):
                return False
        row = db.get(Challenge, (cid, job.id), with_for_update={"read": True}, populate_existing=True)
        return (row and row.attempts < 5 and row.expires_at > clock(db)
                and row.contact == message.recipient.get_secret_value()
                and hmac.compare_digest(row.proof, proof(delivery.otp_key, row, message.code.get_secret_value())))
    hashed = digest(message.token.get_secret_value())
    if job.kind == "register":
        db.execute(text("SELECT set_config('app.registration_digest', :hash, true)"),
                   {"hash": hashed})
        row = db.get(Registration, hashed, with_for_update={"read": True})
        return (row and row.email == message.recipient and row.used_at is None
                and row.expires_at > clock(db) and message.host == f"register.{delivery.base}")
    try:
        slug = slug_from_host(message.host, delivery.base)
    except ValueError:
        return False
    if message.host != f"{slug}.{delivery.base}" or resolve(db, slug) != cid:
        return False
    invite = job.kind == "invite"
    member = db.scalar(select(Member).where(
        Member.company_id == cid, Member.email == message.recipient,
        (Member.invite_digest if invite else Member.reset_digest) == hashed,
        ~Member.active if invite else Member.active,
    ).with_for_update(read=True))
    until = member and (member.invite_until if invite else member.reset_until)
    return until and until > clock(db)


def finish(job, state):
    job.state, job.payload = state, None


def process(engine, delivery, cid, key=None, slug=None):
    """Только локальный вызов после commit или доверенный контекст из run."""
    if not delivery.local and not slug:
        raise ValueError("Missing worker scope")
    with Session(engine) as db, db.begin():
        if not scope(db, cid, slug):
            return False
        now = clock(db)
        query = select(Job).where(Job.company_id == cid, Job.state == "ready",
                                  Job.due_at <= now, Job.channel.in_(delivery.providers))
        if key:
            query = query.where(Job.id == key)
        job = db.scalar(query.order_by(Job.due_at, Job.id).limit(1).with_for_update(skip_locked=True))
        if not job:
            return False
        if job.expires_at <= now:
            finish(job, "cancelled")
            return True
        try:
            message = delivery.decode(job)
        except (InvalidToken, ValueError, KeyError, TypeError):
            finish(job, "failed")
            return True
        if job.channel == "sms" and (job.attempts or job.reserved_on != now.date()):
            try:
                with db.begin_nested():
                    job.reserved_on = reserve_sms(db, delivery.otp_key, message.recipient.get_secret_value())
            except Failure:
                finish(job, "limited")
                return True
        key, channel = job.id, job.channel
        job.attempts += 1
        job.state, job.due_at = "sending", now + timedelta(minutes=3)
        attempt, deadline = job.attempts, job.due_at

    attempt_query = select(Job).where(
        Job.company_id == cid, Job.id == key, Job.state == "sending",
        Job.attempts == attempt, Job.due_at == deadline,
    ).with_for_update()
    # Квоты SMS уже зафиксированы. Не держим их при проверке диалога и кода.
    with Session(engine) as db, db.begin():
        if not scope(db, cid, slug):
            return True
        job = db.scalar(attempt_query)
        if not job:
            return True
        valid = current(db, job, message, delivery)
        now = clock(db)
        if (not valid or min(job.due_at, job.expires_at) <= now
                or job.channel == "sms" and job.reserved_on != now.date()):
            finish(job, "cancelled")
            return True

    # Номер попытки и срок задают версию отправки. sending не перезахватывается.
    try:
        result = delivery.send(channel, message)
    except Exception:
        result = "uncertain"

    with Session(engine) as db, db.begin():
        if not scope(db, cid, slug):
            return True
        job = db.scalar(attempt_query)
        if not job:
            return True
        if min(job.due_at, job.expires_at) <= clock(db):
            finish(job, "uncertain")
            return True
        if result == "temporary":
            retry = clock(db) + timedelta(seconds=10 * job.attempts)
            if job.attempts < 3 and retry < job.expires_at:
                job.state, job.due_at = "ready", retry
                return True
            result = "failed"
        finish(job, result if result in ("accepted", "failed") else "uncertain")
        return True


def clean_delivery(engine):
    with engine.begin() as db:
        db.execute(text("SELECT public.clean_delivery()"))


def run(engine, delivery, slug, limit=100, *, clean=True):
    if clean:
        clean_delivery(engine)
    with Session(engine) as db, db.begin():
        cid = None
        if slug != "register":
            slug = normalize_slug(slug)
            cid = resolve(db, slug)
            if cid is None:
                return 0
    count = 0
    while count < limit and process(engine, delivery, cid, slug=slug):
        count += 1
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("slug", help="Поддомен компании или register")
    args = parser.parse_args()
    settings = WorkerSettings()
    delivery = Delivery(settings)
    if delivery.local:
        parser.error("В test/development работает только внутрипроцессная имитация")
    engine = build_engine(settings)
    try:
        run(engine, delivery, args.slug)
    finally:
        engine.dispose()


if __name__ == "__main__":
    from app.core.observability import configure_logging
    configure_logging()
    main()
