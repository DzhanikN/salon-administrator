import os

from app.core.config import Settings


def migration_settings() -> Settings:
    return Settings(
        postgres_user=os.getenv("MIGRATION_USER", "salon_migrator"),
        postgres_password=os.environ["MIGRATION_PASSWORD"],
    )
