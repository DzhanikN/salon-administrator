from pydantic import Field, SecretStr

from app.core.config import DatabaseSettings


class MigrationSettings(DatabaseSettings):
    postgres_user: str = Field("salon_migrator", validation_alias="MIGRATION_USER", min_length=1)
    postgres_password: SecretStr = Field(validation_alias="MIGRATION_PASSWORD", min_length=1)


def migration_settings() -> MigrationSettings:
    return MigrationSettings()
