from functools import partial

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import DeclarativeBase

from app.core.config import Settings


class Base(DeclarativeBase):
    pass


def build_engine(settings: Settings, *, migration: bool = False, platform: bool = False) -> Engine:
    url = settings.database_url
    if platform:
        if migration or not settings.platform_password:
            raise InvalidRequestError("Missing platform credentials")
        url = url.set(username="salon_platform", password=settings.platform_password.get_secret_value())
    engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
        hide_parameters=True,
    )
    if not migration:
        role = "salon_platform" if platform else "salon_app"
        event.listen(engine, "connect", partial(verify_runtime_role, role=role))
    return engine


def verify_runtime_role(connection, _record, *, role="salon_app") -> None:
    # Проверяем каждое новое физическое соединение, включая восстановление пула.
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT current_user = %s
               AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)
               AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
               AND NOT EXISTS (
                   SELECT FROM pg_class WHERE relowner = r.oid
                   AND relname IN ('bot_connection', 'bot_receipt', 'bot_dialog', 'bot_reply',
                                   'reminder_policy', 'notification_choice', 'contact_delivery',
                                   'delivery_limits', 'delivery_bucket',
                                   'platform_admin', 'platform_session', 'platform_audit',
                                   'platform_attempt', 'subscription_period', 'subscription_outbox',
                                   'tariff', 'company', 'company_profile', 'member', 'login_session',
                                   'registration', 'auth_attempt', 'trial', 'plan_version', 'owner_event',
                                   'branch', 'staff', 'service', 'staff_branch', 'offering', 'calendar_rule',
                                   'client_account', 'account_session', 'client', 'guest_session', 'guest_challenge', 'appointment',
                                   'appointment_result', 'appointment_history', 'appointment_outbox')
               )
            FROM pg_roles r WHERE rolname = current_user
        """, (role,))
        allowed = cursor.fetchone()[0]
    connection.rollback()
    if not allowed:
        raise InvalidRequestError("Unsafe application database role")
