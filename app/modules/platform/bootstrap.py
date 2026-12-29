"""Однократная локальная инициализация из защищённого терминала."""

import sys
from getpass import getpass
from uuid import uuid4

import pyotp
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import PlatformSettings
from app.core.database import build_engine
from app.core.migration_config import migration_settings
from app.modules.access.schemas import Address
from app.modules.access.security import clock, hasher
from app.modules.platform.models import admin, audit
from app.modules.subscriptions.service import lock


def initialize(db, cipher, email, password, seed, code):
    lock(db, "platform:bootstrap")
    if db.scalar(select(admin.c.id).limit(1)):
        raise ValueError("Администратор уже создан")
    now = clock(db)
    if not 15 <= len(password) <= 256 or not pyotp.TOTP(seed).verify(code, for_time=now):
        raise ValueError("Проверьте длину пароля и второй фактор")
    actor = uuid4()
    db.execute(admin.insert().values(id=actor, email=Address(email=email).email,
                                     password_hash=hasher.hash(password), active=True,
                                     seed=cipher.encrypt(seed.encode()).decode(),
                                     last_step=int(now.timestamp()) // 30))
    db.execute(audit.insert().values(actor=actor, key=uuid4(), action="bootstrap",
                                     occurred_at=now, fingerprint="", result={}))
    return actor


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit("Нужен интерактивный терминал")
    config = migration_settings()
    key = PlatformSettings().platform_totp_key
    if not key:
        raise SystemExit("Задайте PLATFORM_TOTP_KEY")
    cipher = Fernet(key.get_secret_value().encode())
    email = Address(email=input("Email: ")).email
    password = getpass("Пароль (15–256 символов): ")
    if password != getpass("Повторите пароль: "):
        raise SystemExit("Пароли не совпадают")
    seed = pyotp.random_base32()
    print("Добавьте ключ TOTP в приложение и очистите историю терминала:", seed)
    code = getpass("Текущий код: ")
    engine = build_engine(config, migration=True)
    try:
        with Session(engine) as db, db.begin():
            initialize(db, cipher, email, password, seed, code)
    except ValueError:
        raise SystemExit("Ошибка инициализации администратора") from None
    finally:
        engine.dispose()
    print("Администратор создан. Для входа дождитесь следующего кода.")


if __name__ == "__main__":
    from app.core.observability import configure_logging
    configure_logging()
    main()
