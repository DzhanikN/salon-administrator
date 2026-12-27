import hashlib
import secrets
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.access.api import event
from app.modules.access.permissions import Principal
from app.modules.access.security import Failure
from app.modules.bots.adapters import Messenger, Transport
from app.modules.bots.models import Connection, Receipt
from app.modules.bots.vault import Vault
from app.modules.companies.api import Tenant, bind_company
from app.modules.bots.flow import advance

HOOK = "/api/v1/bots/webhook"


class Bots:
    def __init__(self, base: str, vault: Vault, adapters: dict[str, Messenger]):
        self.host = f"api.{base}"
        self.vault = vault
        self.adapters = adapters

    def url(self, row):
        return f"https://{self.host}{HOOK}/{row.id}"

    @staticmethod
    def find(user: Principal, channel: str):
        user.require("admin")
        return user.tenant.session.scalar(select(Connection).where(
            Connection.company_id == user.tenant.company_id, Connection.channel == channel
        ).with_for_update())

    def reserve(self, user: Principal, channel: str, token: str) -> UUID:
        row = self.find(user, channel)
        if row:
            current, _ = self.vault.get(row.id, row.secret_ref)
            if secrets.compare_digest(current.encode(), token.encode()):
                return row.id
            raise Failure(409, "channel_in_use")
        adapter = self.adapters[channel]
        bot_id = adapter.identify(token)
        if adapter.hooks(token):
            raise Failure(409, "webhook_in_use")
        db = user.tenant.session
        key = uuid4()
        ref = self.vault.put(db, key, token, secrets.token_hex(32))
        db.add(Connection(id=key, company_id=user.tenant.company_id, channel=channel,
                          bot_id=bot_id, secret_ref=ref, version=1))
        event(user.tenant, user.member, f"bot_reserved:{channel}")
        try:
            db.flush()
        except IntegrityError as exc:
            if exc.orig.sqlstate == "23505":
                raise Failure(409, "bot_in_use") from None
            raise
        return key

    def manage(self, user: Principal, channel: str, action: str, *,
               key=None, version=None, replacement=None, local_only=False):
        row = self.find(user, channel)
        if not row:
            if action == "disconnect":
                return
            raise Failure(404, "not_found")
        if key and row.id != key:
            raise Failure(409, "connection_changed")

        db = user.tenant.session
        if action == "disconnect" and local_only:
            if version != row.version:
                raise Failure(409, "connection_changed")
            self.vault.retire(db, row.secret_ref)
            db.delete(row)
            event(user.tenant, user.member, f"bot_revoked_locally:{channel}")
            return

        current, secret = self.vault.get(row.id, row.secret_ref)
        changed = replacement and not secrets.compare_digest(current.encode(), replacement.encode())
        if version is not None and version != row.version:
            if action == "rotate" and not changed and version + 1 == row.version:
                return row
            raise Failure(409, "connection_changed")
        token = replacement or current
        adapter = self.adapters[channel]
        if isinstance(adapter, Transport):
            adapter = adapter.connected(row.id)
        if adapter.identify(token) != row.bot_id:
            raise Failure(409, "different_bot")
        url = self.url(row)
        hooks = adapter.hooks(token)
        if action == "disconnect":
            if url in hooks:
                adapter.remove(token, url)
            self.vault.retire(db, row.secret_ref)
            db.delete(row)
            event(user.tenant, user.member, f"bot_disconnected:{channel}")
            return

        if hooks - {url}:
            raise Failure(409, "webhook_in_use")
        if not hooks:
            if action == "check":
                raise Failure(409, "webhook_missing")
            adapter.install(token, url, secret)
            event(user.tenant, user.member, f"bot_installed:{channel}")
        if changed:
            ref = self.vault.put(db, row.id, token, secret)
            self.vault.retire(db, row.secret_ref)
            row.secret_ref = ref
            row.version += 1
            event(user.tenant, user.member, f"bot_rotated:{channel}")
        return row

    def authenticate(self, db: Session, key: UUID, headers, verified=None):
        cid = db.scalar(text("SELECT public.resolve_bot(:id)"), {"id": key})
        if not cid:
            raise Failure(404, "not_found")
        bind_company(db, cid)
        row = db.scalar(select(Connection).where(
            Connection.company_id == cid, Connection.id == key
        ).with_for_update(read=True))
        if not row:
            raise Failure(404, "not_found")
        # Доверяем только снимку этого запроса после повторного resolve и FOR SHARE.
        if verified == (row.company_id, row.id, row.channel, row.version, row.secret_ref):
            return row
        adapter = self.adapters[row.channel]
        values = headers.getlist(adapter.header)
        if len(values) != 1 or not values[0].isascii():
            raise Failure(403, "invalid_secret")
        _, secret = self.vault.get(row.id, row.secret_ref)
        if not secrets.compare_digest(values[0], secret):
            raise Failure(403, "invalid_secret")
        return row

    def receive(self, db: Session, row: Connection, data: dict, request, tasks):
        if not isinstance(data, dict) or {"company_id", "bot_id", "connection_id"} & data.keys():
            raise Failure(400, "invalid_event")
        try:
            incoming = self.adapters[row.channel].parse(data)
            if not incoming:
                return
            if type(incoming.chat_id) is not int:
                raise ValueError
            event_id = incoming.event_id.encode()
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Failure(400, "invalid_event") from None
        fresh = db.scalar(insert(Receipt).values(
            company_id=row.company_id, connection_id=row.id,
            event_id=hashlib.sha256(event_id).hexdigest(),
        ).on_conflict_do_nothing().returning(Receipt.event_id))
        if fresh and incoming.user_id is not None:
            advance(Tenant(row.company_id, db), row.id, incoming, request, tasks)
