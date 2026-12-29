"""Сверка имён и аутентичности файлов. Запуск владельцем схемы."""

import re
from uuid import UUID

from sqlalchemy import text

from app.core.database import build_engine
from app.core.config import VaultSettings
from app.core.migration_config import migration_settings
from app.modules.access.security import Failure
from app.modules.bots.vault import Vault


def report(engine, vault):
    with engine.begin() as db:
        if not db.scalar(text("""
            SELECT relowner=current_user::regrole AND EXISTS (
                SELECT FROM pg_policy WHERE polrelid=pg_class.oid AND polname='lookup'
                AND current_user::regrole=ANY(polroles))
            FROM pg_class WHERE oid='public.bot_connection'::regclass
        """)):
            raise RuntimeError("Проверьте владельца и политику lookup")
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(2020,14)")):
            return {"busy": 1}
        files = {UUID(hex=p.name) for p in vault.root.iterdir()
                 if re.fullmatch("[a-f0-9]{32}", p.name) and not p.is_symlink() and p.is_file()}
        rows = db.execute(text("SELECT id,secret_ref FROM public.bot_connection")).all()
        missing = invalid = 0
        for connection, ref in rows:
            if ref not in files:
                missing += 1
                continue
            try:
                vault.get(connection, ref)
            except Failure:
                invalid += 1
        return dict(checked=len(rows), missing=missing, invalid=invalid,
                    unreferenced=len(files.difference(ref for _, ref in rows)))


def main():
    settings = migration_settings()
    config = VaultSettings()
    vault = Vault(config.bot_vault_dir, config.bot_vault_key.get_secret_value())
    engine = build_engine(settings, migration=True)
    try:
        result = report(engine, vault)
        print(result)
        return int(any(value for key, value in result.items() if key != "checked"))
    finally:
        engine.dispose()


if __name__ == "__main__":
    from app.core.observability import configure_logging
    configure_logging()
    raise SystemExit(main())
