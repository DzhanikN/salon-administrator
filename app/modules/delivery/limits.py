"""Счётчики попыток, без предположений о стоимости сообщения."""

import hmac
from typing import Annotated

from pydantic import Field
from sqlalchemy import text

from app.modules.access.schemas import Body
from app.modules.access.security import Failure, clock
from app.modules.delivery.models import Limits

Budget = Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
Positive = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


class Policy(Body):
    sms_platform: Budget
    sms_company: Budget
    sms_number: Budget
    verification: Positive
    contact: Positive
    source: Positive
    registration_contact: Positive
    registration_source: Positive


def policy(db, changes=None):
    row = db.get(Limits, 1, with_for_update=changes is not None)
    if changes:
        for name, value in changes.model_dump().items():
            setattr(row, name, value)
    return Policy.model_validate(row, from_attributes=True)


def take(db, scope, label, now):
    return db.scalar(text("SELECT public.reserve_delivery(:scope,:label,:stamp)"),
                     dict(scope=scope, label=label, stamp=now))


def fingerprint(key, value):
    return hmac.digest(key, ("delivery:" + value).encode(), "sha256").hex()


def allow_verification(db, key, contact):
    return take(db, "verification", fingerprint(key, contact.casefold()), clock(db))


def reserve_sms(db, key, number):
    now = clock(db)
    for scope in ("sms_platform", "sms_company", "sms_number"):
        if not take(db, scope, fingerprint(key, number), now):
            raise Failure(429, "sms_limit")
    return now.date()


def authorize(request, db, recipient, registration=False, bot_source=None):
    delivery = request.app.state.delivery
    channel = "email" if "@" in recipient else "sms"
    if channel not in delivery.providers:
        raise Failure(503, "sms_unavailable" if channel == "sms" else "delivery_unavailable")
    if registration:
        db.execute(text("SET LOCAL app.delivery_registration = 'on'"))
    source = bot_source or (request.client.host if request.client else "unknown")
    prefix = "registration_" if registration else ""
    now = clock(db)
    for scope, value in (("source", source), ("contact", recipient.casefold())):
        if not take(db, prefix + scope, fingerprint(delivery.otp_key, value), now):
            raise Failure(429, "sms_limit" if channel == "sms" else "too_many_attempts")
    if channel == "sms":
        return reserve_sms(db, delivery.otp_key, recipient)
