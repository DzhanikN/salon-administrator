"""Доставка секретов и общие лимиты платформы."""

from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.execute("""
        CREATE TABLE contact_delivery (
            id uuid PRIMARY KEY, company_id uuid REFERENCES company(id) ON DELETE CASCADE,
            kind varchar NOT NULL CHECK (kind IN ('register','reset','invite','otp')),
            channel varchar NOT NULL CHECK (channel IN ('sms','email')),
            payload bytea, expires_at timestamptz NOT NULL, due_at timestamptz NOT NULL,
            state varchar NOT NULL CHECK (state IN
                ('ready','sending','accepted','failed','uncertain','cancelled','limited')),
            attempts integer NOT NULL CHECK (attempts BETWEEN 0 AND 3), reserved_on date,
            CHECK ((company_id IS NULL) = (kind='register')),
            CHECK (channel='email' OR (kind='otp' AND reserved_on IS NOT NULL)),
            CHECK ((payload IS NOT NULL) = (state IN ('ready','sending')))
        )
    """)
    op.execute("CREATE INDEX contact_due ON contact_delivery(company_id,state,due_at)")
    op.execute("ALTER TABLE contact_delivery ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE contact_delivery FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY delivery_scope ON contact_delivery TO salon_app USING (
            company_id = nullif(current_setting('app.company_id',true),'')::uuid OR
            (company_id IS NULL AND current_setting('app.delivery_registration',true)='on'
             AND nullif(current_setting('app.company_id',true),'') IS NULL)
        )
    """)
    op.execute("""
        GRANT SELECT, INSERT, UPDATE(payload,state,attempts,due_at,reserved_on)
            ON contact_delivery TO salon_app
    """)
    op.execute("""
        CREATE TABLE delivery_limits (
            id integer PRIMARY KEY CHECK(id=1),
            sms_platform integer NOT NULL CHECK(sms_platform>=0),
            sms_company integer NOT NULL CHECK(sms_company>=0),
            sms_number integer NOT NULL CHECK(sms_number>=0),
            verification integer NOT NULL CHECK(verification>0),
            contact integer NOT NULL CHECK(contact>0), source integer NOT NULL CHECK(source>0),
            registration_source integer NOT NULL CHECK(registration_source>0),
            registration_contact integer NOT NULL CHECK(registration_contact>0)
        )
    """)
    op.execute("INSERT INTO delivery_limits VALUES(1,0,0,0,10,5,60,60,5)")
    op.execute("GRANT SELECT, UPDATE ON delivery_limits TO salon_platform")
    op.execute("""
        CREATE TABLE delivery_bucket (
            bucket varchar PRIMARY KEY, until timestamptz NOT NULL, count integer NOT NULL
        )
    """)
    # Только фиксированный инкремент. Рабочая роль не может читать или сбрасывать счётчики.
    op.execute("""
        CREATE FUNCTION public.reserve_delivery(scope varchar, label varchar, stamp timestamptz)
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            ceiling integer;
            current_count integer;
            deadline timestamptz;
            cid text := nullif(current_setting('app.company_id',true),'');
        BEGIN
            IF stamp IS NULL OR label IS NULL OR stamp > clock_timestamp()
               OR stamp < clock_timestamp() - interval '1 minute' THEN RETURN false; END IF;
            IF scope LIKE 'registration_%' THEN
                IF cid IS NOT NULL OR current_setting('app.delivery_registration',true)
                    IS DISTINCT FROM 'on' THEN RETURN false; END IF;
            ELSIF cid IS NULL THEN RETURN false;
            END IF;
            SELECT CASE scope
                WHEN 'sms_platform' THEN sms_platform WHEN 'sms_company' THEN sms_company
                WHEN 'verification' THEN verification
                WHEN 'sms_number' THEN sms_number WHEN 'source' THEN source WHEN 'contact' THEN contact
                WHEN 'registration_source' THEN registration_source
                WHEN 'registration_contact' THEN registration_contact
            END INTO ceiling FROM public.delivery_limits WHERE id=1 FOR SHARE;
            IF coalesce(ceiling,0)=0 THEN RETURN false; END IF;
            IF scope='sms_platform' THEN label := 'all';
            ELSIF scope='sms_company' THEN label := cid;
            END IF;
            deadline := CASE WHEN scope LIKE 'sms_%' THEN
                (date_trunc('day',stamp AT TIME ZONE 'UTC') + interval '1 day') AT TIME ZONE 'UTC'
                ELSE stamp + interval '15 minutes' END;
            INSERT INTO public.delivery_bucket AS b VALUES(scope || ':' || label, deadline, 1)
            ON CONFLICT (bucket) DO UPDATE SET
                count=CASE WHEN b.until<=stamp THEN 1 ELSE b.count+1 END,
                until=CASE WHEN b.until<=stamp THEN deadline ELSE b.until END
            RETURNING count INTO current_count;
            RETURN current_count<=ceiling;
        END $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.reserve_delivery FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.reserve_delivery TO salon_app")
    op.execute("CREATE POLICY purge_expired ON contact_delivery TO CURRENT_USER USING (true)")
    op.execute("""
        CREATE FUNCTION public.clean_delivery() RETURNS void LANGUAGE sql SECURITY DEFINER
        SET search_path = pg_catalog AS $$
            UPDATE public.contact_delivery SET payload=NULL,
                state=CASE WHEN state='sending' THEN 'uncertain' ELSE 'cancelled' END
            WHERE (state='ready' AND expires_at<=statement_timestamp())
               OR (state='sending' AND least(due_at,expires_at)<=statement_timestamp());
            DELETE FROM public.delivery_bucket WHERE until<=statement_timestamp();
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.clean_delivery FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.clean_delivery TO salon_app")


def downgrade():
    op.execute("DROP FUNCTION public.clean_delivery")
    op.execute("DROP FUNCTION public.reserve_delivery")
    for name in ("delivery_bucket", "delivery_limits", "contact_delivery"):
        op.drop_table(name)
