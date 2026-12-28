"""Атомарная постановка в очередь. Открытое содержимое существует только в памяти."""

import base64
import json
from uuid import uuid4

from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.dialects.postgresql import insert

from app.modules.access.security import clock
from app.modules.delivery.email import Email, TestMailbox
from app.modules.delivery.guest import TestChannel, Verification
from app.modules.delivery.models import Job
from app.modules.delivery.providers import Provider, SMTP, SmsRu


class Delivery:
    def __init__(self, config, mail=None):
        self.base = config.base_domain
        self.local = config.app_env in ("development", "test")
        self.inline = self.local
        self.providers: dict[str, Provider] = {}
        self.channels = {}
        self.mail = None
        self.cipher = None
        self.otp_key = None
        if self.local:
            if mail is not None and type(mail) is not TestMailbox:
                raise RuntimeError("Only TestMailbox is supported in local mode")
            self.mail = mail or TestMailbox()
            self.channels = {name: TestChannel() for name in ("sms", "email")}
            self.providers.update(self.channels)
            self.cipher = Fernet(Fernet.generate_key())
            self.otp_key = base64.urlsafe_b64decode(Fernet.generate_key())
            return
        if mail is not None:
            raise RuntimeError("Production forbids injected delivery")
        if not config.delivery_key or not config.otp_key:
            return
        queue_key = config.delivery_key.get_secret_value()
        proof_key = config.otp_key.get_secret_value()
        try:
            self.cipher = Fernet(queue_key.encode())
            self.otp_key = base64.b64decode(proof_key, altchars=b"-_", validate=True)
            if len(self.otp_key) != 32 or self.otp_key == base64.urlsafe_b64decode(queue_key):
                raise ValueError
        except ValueError:
            raise RuntimeError("Invalid or reused delivery keys") from None
        if (config.smtp_host.strip() and config.smtp_user.strip() and config.smtp_from
                and config.smtp_password and config.smtp_password.get_secret_value().strip()):
            self.providers["email"] = SMTP(config)
        if (config.sms_ru_sender.strip() and config.sms_ru_api_id
                and config.sms_ru_api_id.get_secret_value().strip()):
            self.providers["sms"] = SmsRu(config)

    def send(self, channel, message):
        if self.local:
            target = self.mail if isinstance(message, Email) else self.channels[channel]
            target.send(message)
            return "accepted"
        return self.providers[channel].send(message)

    def decode(self, job):
        raw = json.loads(self.cipher.decrypt(job.payload))
        if raw["identity"] != [str(job.id), str(job.company_id), job.kind, job.channel]:
            raise ValueError
        secret = SecretStr(raw["secret"])
        if job.kind == "otp":
            return Verification(job.id, SecretStr(raw["to"]), secret)
        return Email(raw["to"], job.kind, raw["host"], secret)


def enqueue_alert(db, delivery, cid, key, recipient, host, end, deadline):
    payload = dict(identity=[str(key), str(cid), "subscription", "email"],
                   to=recipient, host=host, secret=end)
    db.execute(insert(Job).values(
        id=key, company_id=cid, channel="email", kind="subscription", state="ready",
        payload=delivery.cipher.encrypt(json.dumps(payload).encode()), attempts=0,
        due_at=clock(db), expires_at=deadline,
    ).on_conflict_do_nothing(index_elements=[Job.id]))


def enqueue(request, tasks, db, company_id, message, expires, reserved_on=None):
    delivery = request.app.state.delivery
    if isinstance(message, Email):
        key, kind = uuid4(), message.purpose
        payload = dict(to=message.recipient, host=message.host, secret=message.token.get_secret_value())
    else:
        key, kind = message.challenge_id, "otp"
        payload = dict(to=message.recipient.get_secret_value(), secret=message.code.get_secret_value())
    channel = "email" if "@" in payload["to"] else "sms"
    payload["identity"] = [str(key), str(company_id), kind, channel]
    db.add(Job(id=key, company_id=company_id, channel=channel, kind=kind, state="ready",
               payload=delivery.cipher.encrypt(json.dumps(payload).encode()), attempts=0,
               due_at=clock(db), expires_at=expires, reserved_on=reserved_on))
    if delivery.inline:
        from app.modules.delivery.worker import process
        tasks.add_task(process, request.app.state.engine, delivery, company_id, key)
