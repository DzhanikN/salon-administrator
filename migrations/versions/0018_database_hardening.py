"""Область регистрации, закрытые счётчики и минимальные права записи."""

from alembic import op

revision = "0018"
down_revision = "0017"

APP_UPDATES = {
    "company_profile": "name,logo_url,primary_color,secondary_color,public_email,public_phone,"
                       "timezone,manual_confirmation,slot_step_minutes,client_cutoff_minutes",
    "registration": "digest,expires_at,used_at,company_id,key_hash,fingerprint",
    "member": "verified_at,password_hash,role,active,reset_digest,reset_until,staff_id,"
              "invite_digest,invite_until",
    "login_session": "revoked_at",
    "branch": "name,address,phone,email,timezone,active",
    "staff": "name,description,active",
    "service": "name,description,base_price_kopecks,duration_minutes,active",
    "staff_branch": "active",
    "offering": "price_override_kopecks,active",
    "calendar_rule": "kind,branch_id,valid_from,valid_until,local_start,local_end",
    "client": "verified_at",
    "guest_challenge": "id,attempts,proof,expires_at",
    "guest_session": None,
    "reminder_policy": "hours,changed_at",
    "notification_choice": "connection_id,user_id,generation,consent,chosen_at",
}
LIMITS = ("sms_platform,sms_company,sms_number,verification,contact,source,"
          "registration_source,registration_contact")
ATTEMPTS = {"auth_attempt": "salon_app", "platform_attempt": "salon_platform"}
SCOPE = """
    nullif(current_setting('app.company_id',true),'') IS NULL
    AND current_setting('app.delivery_registration',true)='on'
    AND (digest = nullif(current_setting('app.registration_digest',true),'')
         OR (used_at IS NULL AND encode(sha256(convert_to(email,'UTF8')),'hex')
             = current_setting('app.registration_email',true)))
"""


def grant_function(signature, role):
    op.execute(f"REVOKE ALL ON FUNCTION public.{signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{signature} TO {role}")


def upgrade():
    # На уже обновлённой БД однозначно распознаются только отправленные ответы.
    # У неотправленных нет метки, отделяющей старые тестовые от новых рабочих.
    op.execute("ALTER TABLE public.bot_reply NO FORCE ROW LEVEL SECURITY")
    op.execute("UPDATE public.bot_reply SET phase='sent' WHERE sent AND phase='ready'")
    op.execute("ALTER TABLE public.bot_reply FORCE ROW LEVEL SECURITY")

    for table, columns in APP_UPDATES.items():
        op.execute(f"REVOKE UPDATE ON public.{table} FROM salon_app")
        if columns:
            op.execute(f"GRANT UPDATE({columns}) ON public.{table} TO salon_app")
    op.execute("REVOKE UPDATE ON public.delivery_limits FROM salon_platform")
    op.execute(f"GRANT UPDATE({LIMITS}) ON public.delivery_limits TO salon_platform")

    op.execute("ALTER TABLE public.registration ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.registration FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY registration_scope ON public.registration TO salon_app
        USING ({SCOPE}) WITH CHECK ({SCOPE})
    """)

    for table, role in ATTEMPTS.items():
        op.execute(f"REVOKE ALL ON public.{table} FROM {role}")
        op.execute(f"""
            CREATE FUNCTION public.take_{table}(key_hash text) RETURNS integer
            LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            DECLARE n integer;
            BEGIN
                IF key_hash IS NULL OR key_hash !~ '^[0-9a-f]{{64}}$' THEN
                    RAISE EXCEPTION 'Invalid bucket' USING ERRCODE='22023';
                END IF;
                INSERT INTO public.{table} AS b(bucket, until, count)
                VALUES (key_hash, now() + interval '15 minutes', 1)
                ON CONFLICT (bucket) DO UPDATE SET
                    count = CASE WHEN b.until <= now() THEN 1 ELSE b.count + 1 END,
                    until = CASE WHEN b.until <= now() THEN excluded.until ELSE b.until END
                RETURNING count INTO n;
                RETURN n;
            END $$
        """)
        grant_function(f"take_{table}(text)", role)

    # FOR SHARE требует UPDATE хотя бы одного столбца. Доверенной функции
    # передаём только отпечаток, контекст проверяем даже при владельце-суперпользователе.
    op.execute("""
        CREATE FUNCTION public.lock_guest(key_hash text) RETURNS SETOF public.guest_session
        LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
            SELECT g.* FROM public.guest_session g
            WHERE g.company_id=nullif(current_setting('app.company_id',true),'')::uuid
              AND g.digest=key_hash AND NOT g.revoked FOR SHARE
        $$
    """)
    grant_function("lock_guest(text)", "salon_app")

    # Повторное приглашение допускает другую роль только для неактивного персонала.
    op.execute("""
        CREATE FUNCTION public.guard_member_role() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF OLD.role IS DISTINCT FROM NEW.role AND
               (OLD.role='owner' OR NEW.role='owner' OR OLD.active OR NEW.active
                OR NEW.invite_digest IS NULL) THEN
                RAISE EXCEPTION 'Invalid role transition' USING ERRCODE='42501';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.guard_member_role() FROM PUBLIC")
    op.execute("""
        CREATE TRIGGER guard_member_role BEFORE UPDATE OF role ON public.member
        FOR EACH ROW WHEN (current_user='salon_app') EXECUTE FUNCTION public.guard_member_role()
    """)
    # Даже с UPDATE(revoked_at) нельзя вернуть ранее отозванную сессию.
    op.execute("""
        CREATE FUNCTION public.guard_revocation() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION 'Cannot undo revocation' USING ERRCODE='42501';
        END $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.guard_revocation() FROM PUBLIC")
    for table in ("login_session", "platform_session", "account_session"):
        undo = ("OLD.revoked AND NOT NEW.revoked" if table == "account_session"
                else "OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS NULL")
        op.execute(f"""
            CREATE TRIGGER guard_revocation BEFORE UPDATE ON public.{table}
            FOR EACH ROW WHEN ({undo}) EXECUTE FUNCTION public.guard_revocation()
        """)


def downgrade():
    for table in ("login_session", "platform_session", "account_session"):
        op.execute(f"DROP TRIGGER guard_revocation ON public.{table}")
    op.execute("DROP FUNCTION public.guard_revocation()")
    op.execute("DROP TRIGGER guard_member_role ON public.member")
    op.execute("DROP FUNCTION public.guard_member_role()")
    op.execute("DROP FUNCTION public.lock_guest(text)")
    for table, role in ATTEMPTS.items():
        op.execute(f"DROP FUNCTION public.take_{table}(text)")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON public.{table} TO {role}")
    op.execute("DROP POLICY registration_scope ON public.registration")
    op.execute("ALTER TABLE public.registration NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.registration DISABLE ROW LEVEL SECURITY")
    for table, columns in APP_UPDATES.items():
        if columns:
            op.execute(f"REVOKE UPDATE({columns}) ON public.{table} FROM salon_app")
        op.execute(f"GRANT UPDATE ON public.{table} TO salon_app")
    op.execute(f"REVOKE UPDATE({LIMITS}) ON public.delivery_limits FROM salon_platform")
    op.execute("GRANT UPDATE ON public.delivery_limits TO salon_platform")
