from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

from app.core.domains import normalize_domain


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", hide_input_in_errors=True
    )

    app_env: Literal["production", "development", "test"] = "production"
    base_domain: str = "salon.test"
    _validate_domain = field_validator("base_domain")(normalize_domain)

    platform_password: SecretStr | None = Field(default=None, min_length=1)
    platform_totp_key: SecretStr | None = Field(default=None, min_length=1)
    bot_vault_key: SecretStr | None = None
    bot_vault_dir: str | None = None

    postgres_host: str = Field(min_length=1)
    postgres_port: int = Field(ge=1, le=65535)
    postgres_db: str = Field(min_length=1)
    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr = Field(min_length=1)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )
