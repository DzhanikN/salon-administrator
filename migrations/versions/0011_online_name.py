"""Необязательное имя в онлайн-визите."""

from alembic import op

revision = "0011"
down_revision = "0010"


def identity(name_rule):
    op.execute(f"""
        ALTER TABLE appointment DROP CONSTRAINT appointment_identity,
        ADD CONSTRAINT appointment_identity CHECK (
            (source='online' AND client_id IS NOT NULL AND guest_digest IS NOT NULL
             AND ({name_rule}) AND unverified_contact IS NULL)
            OR
            (source='manual' AND client_id IS NULL AND guest_digest IS NULL
             AND client_name IS NOT NULL AND length(btrim(client_name)) BETWEEN 1 AND 150
             AND (version > 1 OR status='confirmed'))
        )
    """)


def upgrade():
    identity("client_name IS NULL OR length(btrim(client_name)) BETWEEN 1 AND 150")


def downgrade():
    # При наличии онлайн-имён проверка остановит откат без потери данных.
    identity("client_name IS NULL")
