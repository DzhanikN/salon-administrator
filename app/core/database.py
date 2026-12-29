from functools import partial

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import DeclarativeBase

from app.core.config import DatabaseSettings


class Base(DeclarativeBase):
    pass


def build_engine(settings: DatabaseSettings, *, migration: bool = False, platform: bool = False,
                 counter: bool = False) -> Engine:
    url = settings.database_url
    if platform:
        if migration or not settings.platform_password:
            raise InvalidRequestError("Missing platform credentials")
        url = url.set(username="salon_platform", password=settings.platform_password.get_secret_value())
    args = {"connect_timeout": settings.db_connect_timeout}
    if not migration:
        args["options"] = (f"-c statement_timeout={settings.db_statement_ms} "
                           f"-c lock_timeout={settings.db_lock_ms} "
                           f"-c idle_in_transaction_session_timeout={settings.db_idle_ms}")
    engine = create_engine(
        url,
        pool_pre_ping=True,
        pool_size=settings.db_counter_size if counter else settings.db_pool_size,
        max_overflow=0 if counter else settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout,
        connect_args=args,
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
               AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb
                        OR rolreplication OR rolinherit)
               AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
               AND NOT has_database_privilege(r.oid, current_database(), 'CREATE')
               AND NOT has_schema_privilege(r.oid, 'public', 'CREATE')
               AND NOT EXISTS (
                   SELECT FROM pg_proc p
                   WHERE p.pronamespace = 'public'::regnamespace
                     AND (p.proowner = r.oid OR (
                         p.prosecdef AND has_function_privilege(r.oid,p.oid,'EXECUTE')
                         AND CASE current_user WHEN 'salon_app'
                             THEN p.proname = 'take_platform_attempt'
                             ELSE p.proname <> 'take_platform_attempt' END
                     ))
               )
               AND NOT EXISTS (
                   SELECT FROM pg_class c
                   WHERE c.relnamespace = 'public'::regnamespace
                     AND c.relowner = r.oid
               )
               AND NOT EXISTS (
                   SELECT FROM pg_class c
                   WHERE c.relnamespace = 'public'::regnamespace
                     AND c.relkind IN ('r','p','v','m','f')
                     AND (
                       has_table_privilege(r.oid,c.oid,'UPDATE,TRUNCATE,TRIGGER,REFERENCES')
                       OR ((c.relname IN ('auth_attempt','platform_attempt','delivery_bucket','bot_rate')
                            OR (current_user='salon_platform' AND c.relname='registration'))
                           AND (has_any_column_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE')
                                OR has_table_privilege(r.oid,c.oid,'DELETE')))
                       OR (c.relname='registration' AND
                           (NOT c.relrowsecurity OR NOT c.relforcerowsecurity))
                       OR (c.relname IN ('login_session','guest_session','account_session',
                                        'platform_session') AND EXISTS (
                           SELECT FROM pg_attribute a
                           WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
                             AND has_column_privilege(r.oid,c.oid,a.attnum,'UPDATE')
                             AND NOT (
                                 (current_user='salon_app' AND c.relname='login_session'
                                  AND a.attname='revoked_at')
                                 OR (current_user='salon_app' AND c.relname='account_session'
                                     AND a.attname='revoked')
                                 OR (current_user='salon_platform' AND c.relname='platform_session'
                                     AND a.attname='revoked_at')
                             )
                       ))
                     )
               )
            FROM pg_roles r WHERE rolname = current_user
        """, (role,))
        allowed = cursor.fetchone()[0]
    connection.rollback()
    if not allowed:
        raise InvalidRequestError("Unsafe application database role")
