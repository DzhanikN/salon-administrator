"""Реестр и изолированные профили компаний."""

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "company",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("slug", sa.String(63), nullable=False, unique=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.CheckConstraint(
            "slug COLLATE \"C\" ~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'",
            name="company_slug_format",
        ),
        sa.CheckConstraint(
            "slug NOT IN ('admin','api','app','assets','auth','cdn','docs','mail',"
            "'platform','register','static','status','support','www')",
            name="company_slug_allowed",
        ),
        sa.CheckConstraint("state IN ('active', 'disabled')", name="company_state"),
    )
    op.create_table(
        "company_profile",
        sa.Column("company_id", sa.Uuid(), sa.ForeignKey("company.id"), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("logo_url", sa.String()),
        sa.Column("primary_color", sa.String()),
        sa.Column("secondary_color", sa.String()),
        sa.Column("public_email", sa.String()),
        sa.Column("public_phone", sa.String()),
        sa.Column("timezone", sa.String(), nullable=False),
        sa.Column("manual_confirmation", sa.Boolean(), nullable=False),
    )
    op.execute("""
        CREATE FUNCTION public.resolve_company(requested_slug text) RETURNS uuid
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT id FROM public.company WHERE slug = requested_slug AND state = 'active'
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION public.resolve_company(text) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.resolve_company(text) TO salon_app")
    op.execute("ALTER TABLE public.company_profile ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.company_profile FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_only ON public.company_profile
        USING (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
        WITH CHECK (company_id = NULLIF(current_setting('app.company_id', true), '')::uuid)
    """)
    op.execute("GRANT USAGE ON SCHEMA public TO salon_app")
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.company_profile TO salon_app")


def downgrade() -> None:
    op.execute("DROP FUNCTION public.resolve_company(text)")
    op.drop_table("company_profile")
    op.drop_table("company")
