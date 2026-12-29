"""Периодическое обслуживание всех активных компаний."""

import argparse
import logging
import signal
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

from sqlalchemy import text

from app.core.config import WorkerSettings
from app.core.database import build_engine
from app.modules.bookings import worker as bookings
from app.modules.bots import worker as notifications
from app.modules.bots.adapters import Max, Telegram
from app.modules.bots.service import Bots
from app.modules.bots.vault import Vault
from app.modules.delivery import worker as contacts
from app.modules.delivery.queue import Delivery
from app.modules.subscriptions import alerts

BATCH = 10
log = logging.getLogger(__name__)


def clean(engine):
    with engine.begin() as db:
        db.execute(text("SELECT public.clean_service()"))


def serve(engine, delivery, bots, stop, *, once=False, delay=2, cleanup_interval=60,
          heartbeat=None):
    errors = 0

    def attempt(name, operation, *args, **kwargs):
        if stop.is_set():
            return 0
        try:
            operation(*args, **kwargs)
            return 0
        except Exception:
            log.error("Ошибка обслуживания %s", name)
            return 1

    def company(slug):
        failed = attempt("bookings", bookings.run, engine, slug, BATCH)
        failed += attempt("alerts", alerts.run, engine, delivery, slug)
        failed += attempt("contacts", contacts.run, engine, delivery, slug, BATCH, clean=False)
        if bots:
            failed += attempt("bots", notifications.run, engine, slug, bots, BATCH)
        return failed

    next_cleanup = None
    cursor = ""
    with ThreadPoolExecutor(max_workers=4) as pool:
        while not stop.is_set():
            previous_errors = errors
            now = monotonic()
            if next_cleanup is None or (not once and now >= next_cleanup):
                next_cleanup = now + cleanup_interval
                errors += attempt("cleanup", clean, engine)
                errors += attempt("delivery cleanup", contacts.clean_delivery, engine)
            errors += attempt("register", contacts.run, engine, delivery, "register", BATCH, clean=False)
            try:
                with engine.connect() as db:
                    page = db.scalars(text(
                        "SELECT slug FROM public.active_slugs(:cursor) AS slug ORDER BY slug"
                    ), dict(cursor=cursor)).all()
            except Exception:
                log.error("Ошибка обхода")
                if once:
                    return 1
                stop.wait(delay)
                continue
            errors += sum(pool.map(company, page))
            if heartbeat and not stop.is_set() and errors == previous_errors:
                heartbeat()
            if len(page) == 32:
                cursor = page[-1]
            elif once:
                break
            else:
                cursor = ""
                stop.wait(delay)
    return int(bool(errors))


def main(heartbeat=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = WorkerSettings()
    if settings.app_env != "production":
        parser.error("Локальная имитация доступна только внутри тестового процесса")
    delivery = Delivery(settings)
    bots = rates = None
    if settings.bot_vault_dir or settings.bot_vault_key:
        if not (settings.bot_vault_dir and settings.bot_vault_key):
            parser.error("Нужны обе настройки Vault")
        vault = Vault(settings.bot_vault_dir, settings.bot_vault_key.get_secret_value())
        rates = build_engine(settings, counter=True)
        bots = Bots(settings.base_domain, vault, {"telegram": Telegram(rates), "max": Max(rates)})
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    engine = build_engine(settings)
    try:
        return serve(engine, delivery, bots, stop, once=args.once,
                     cleanup_interval=settings.cleanup_interval, heartbeat=heartbeat)
    finally:
        engine.dispose()
        if rates:
            rates.dispose()


if __name__ == "__main__":
    from app.core.observability import configure_logging
    configure_logging()
    raise SystemExit(main())
