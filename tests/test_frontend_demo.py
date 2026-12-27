import secrets

import pytest

from app.core.config import Settings
from scripts import frontend_demo


@pytest.mark.parametrize("override", [
    {"app_env": "production"},
    {"app_env": "development"},
    {"postgres_db": "salon_test"},
    {"postgres_db": "salon"},
    {"postgres_host": "db.example.org"},
    {"postgres_user": "salon_migrator"},
    {"base_domain": "example.org"},
])
def test_demo_refuses_unsafe_settings_before_startup(monkeypatch, override):
    config = Settings(_env_file=None, app_env="test", base_domain="salon.test",
                      postgres_host="127.0.0.1", postgres_port=55432,
                      postgres_db="salon_demo_test", postgres_user="salon_app",
                      postgres_password=secrets.token_urlsafe())
    monkeypatch.setattr(frontend_demo, "Settings", lambda: config.model_copy(update=override))
    monkeypatch.setattr(frontend_demo, "create_app", lambda *a, **kw: pytest.fail("Запуск приложения"))
    with pytest.raises(RuntimeError, match="APP_ENV=test"):
        frontend_demo.main()
