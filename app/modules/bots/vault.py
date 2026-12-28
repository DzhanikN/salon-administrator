import logging
import os
from pathlib import Path
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.modules.access.security import Failure


class Vault:
    """Каждая версия неизменяема. Удаляем предыдущую только после фиксации."""

    def __init__(self, path: str, key: str):
        self.root = Path(path).resolve()
        if not Path(path).is_absolute() or not self.root.is_dir() or self.root.is_relative_to(
            Path(__file__).resolve().parents[3]
        ):
            raise RuntimeError("Use a private directory outside the repository")
        self.cipher = Fernet(key.encode())

    def put(self, db: Session, connection: UUID, token: str, secret: str) -> UUID:
        db.execute(text("SELECT pg_advisory_xact_lock_shared(2020, 14)"))
        ref = uuid4()
        payload = self.cipher.encrypt(f"{connection}:{ref}:{secret}:{token}".encode())
        try:
            fd = os.open(self.root / ref.hex, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                         getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
        except OSError:
            raise Failure(503, "vault_unavailable") from None
        event.listen(db, "after_rollback", lambda _: self.erase(ref), once=True)
        return ref

    def get(self, connection: UUID, ref: UUID) -> tuple[str, str]:
        try:
            raw = self.cipher.decrypt((self.root / ref.hex).read_bytes()).decode()
            owner, stored, secret, token = raw.split(":", 3)
            if owner == str(connection) and stored == str(ref):
                return token, secret
        except (OSError, InvalidToken, ValueError):
            pass
        raise Failure(503, "vault_unavailable")

    def erase(self, ref: UUID):
        try:
            (self.root / ref.hex).unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).error("Bot vault cleanup required")

    def retire(self, db: Session, ref: UUID):
        db.execute(text("SELECT pg_advisory_xact_lock_shared(2020, 14)"))
        event.listen(db, "after_commit", lambda _: self.erase(ref), once=True)
