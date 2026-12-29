from typing import Literal

from pydantic import EmailStr, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

from app.core.domains import normalize_domain


class Environment(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", hide_input_in_errors=True, extra="forbid"
    )

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        # Один файл, но только известные поля своего процесса. Опечатки оставляем
        # валидатору. Пароль миграций из файла запрещён для всех процессов.
        def scoped_file():
            known = set(Settings.model_fields) | {"migration_user"}
            values = dotenv_settings()
            if "migration_password" in dotenv_settings.env_vars:
                raise ValueError("MIGRATION_PASSWORD разрешён только в окружении процесса")
            fields = {(field.validation_alias or name).lower()
                      for name, field in cls.model_fields.items()}
            return {k: v for k, v in values.items()
                    if k.lower() in fields or k.lower() not in known}
        return init_settings, env_settings, scoped_file, file_secret_settings


class DatabaseSettings(Environment):
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=2, ge=0, le=100)
    db_counter_size: int = Field(default=2, ge=1, le=20)
    db_pool_timeout: float = Field(default=3, gt=0, le=60)
    db_connect_timeout: int = Field(default=3, ge=2, le=60)
    db_statement_ms: int = Field(default=15000, ge=100, le=300000)
    db_lock_ms: int = Field(default=5000, ge=100, le=60000)
    db_idle_ms: int = Field(default=30000, ge=1000, le=300000)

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


class VaultSettings(Environment):
    bot_vault_key: SecretStr | None = None
    bot_vault_dir: str | None = None


class WorkerSettings(DatabaseSettings, VaultSettings):
    app_env: Literal["production", "development", "test"] = "production"
    base_domain: str = "salon.test"
    _validate_domain = field_validator("base_domain")(normalize_domain)

    delivery_key: SecretStr | None = None
    otp_key: SecretStr | None = None
    smtp_host: str = ""
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_user: str = ""
    smtp_password: SecretStr | None = None
    smtp_from: EmailStr | Literal[""] = ""
    sms_ru_api_id: SecretStr | None = None
    sms_ru_sender: str = ""
    cleanup_interval: int = Field(default=60, ge=1)
    delivery_timeout: int = Field(default=5, ge=1, le=30)


class PlatformSettings(Environment):
    platform_password: SecretStr | None = Field(default=None, min_length=1)
    platform_totp_key: SecretStr | None = Field(default=None, min_length=1)


class Settings(WorkerSettings, PlatformSettings):
    proxy_socket: str = Field(default="/run/salon/api.sock", pattern=r"^/[^\x00]+$")
