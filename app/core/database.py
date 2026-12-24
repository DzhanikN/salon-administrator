from sqlalchemy import Engine, create_engine, event
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import DeclarativeBase

from app.core.config import Settings


class Base(DeclarativeBase):
    pass


def build_engine(settings: Settings, *, migration: bool = False) -> Engine:
    engine = create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
        hide_parameters=True,
    )
    if not migration:
        event.listen(engine, "connect", verify_runtime_role)
    return engine


def verify_runtime_role(connection, _record) -> None:
    # Проверяем каждое новое физическое соединение, включая восстановление пула.
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT current_user = 'salon_app'
               AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)
               AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
               AND NOT EXISTS (
                   SELECT FROM pg_class WHERE relowner = r.oid
                   AND relname IN ('company', 'company_profile', 'member', 'login_session',
                                   'registration', 'auth_attempt', 'trial', 'plan_version', 'owner_event',
                                   'branch', 'staff', 'service', 'staff_branch', 'offering', 'calendar_rule',
                                   'client_account', 'account_session', 'client', 'guest_session', 'guest_challenge', 'appointment',
                                   'appointment_result', 'appointment_history', 'appointment_outbox')
               )
            FROM pg_roles r WHERE rolname = current_user
        """)
        allowed = cursor.fetchone()[0]
    connection.rollback()
    if not allowed:
        raise InvalidRequestError("Unsafe application database role")
