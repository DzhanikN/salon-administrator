"""Точки входа production. Настройки читаются до начала обработки."""
import json
import os
import socket
import sys
import time
from pathlib import Path

from app.core.observability import configure_logging


def secret(name):
    value = (Path("/run/secrets") / name).read_text().strip()
    if not value:
        raise ValueError
    return value


def configure(role):
    from cryptography.fernet import Fernet

    from app.core.config import Settings, WorkerSettings
    from app.core.database import build_engine
    from app.modules.delivery.queue import Delivery

    api = role == "api"
    files = {"POSTGRES_PASSWORD": "app", "BOT_VAULT_KEY": "vault",
             "OTP_KEY": "otp", "DELIVERY_KEY": "delivery"}
    if api:
        files.update(PLATFORM_PASSWORD="platform", PLATFORM_TOTP_KEY="totp")
    values = {key: secret(name) for key, name in files.items()}
    if len(set(values.values())) != len(values):
        raise ValueError
    for name, value in values.items():
        if name.endswith("_KEY"):
            Fernet(value.encode())
    channels = json.loads(secret("channels"))
    smtp = {"SMTP_HOST", "SMTP_PASSWORD", "SMTP_USER", "SMTP_FROM"}
    sms = {"SMS_RU_API_ID", "SMS_RU_SENDER"}
    if set(channels) - smtp - sms - {"SMTP_PORT"}:
        raise ValueError
    os.environ.update(values, **channels)
    cfg = Settings() if api else WorkerSettings()
    if (cfg.app_env != "production" or "." not in cfg.base_domain
            or cfg.db_lock_ms >= cfg.db_statement_ms):
        raise ValueError
    providers = Delivery(cfg).providers
    if ((smtp | {"SMTP_PORT"}) & channels.keys() and "email" not in providers
            or sms & channels.keys() and "sms" not in providers):
        raise ValueError
    for platform in ([False, True] if api else [False]):
        engine = build_engine(cfg, platform=platform)
        with engine.connect():
            pass
        engine.dispose()
    return cfg


def serve_api(cfg):
    import uvicorn

    from app.main import create_app

    path = Path(cfg.proxy_socket)
    directory = path.parent.stat()
    if (directory.st_uid, directory.st_gid, directory.st_mode & 0o777) != (10001, 10002, 0o750):
        raise PermissionError
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(path))
        path.chmod(0o660)
        server = uvicorn.Server(uvicorn.Config(
            create_app(cfg, server_logging=True), proxy_headers=False,
            access_log=False, log_config=None, loop="asyncio", http="h11"))
        server.run(sockets=[sock])
        if not server.started:
            raise RuntimeError


def ready():
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(4)
        sock.connect("/run/salon/api.sock")
        host = "register." + os.environ["BASE_DOMAIN"]
        sock.sendall((f"GET /health/ready HTTP/1.1\r\nHost: {host}\r\n"
                      "X-Forwarded-Proto: https\r\nX-Forwarded-For: 127.0.0.1\r\n"
                      "Connection: close\r\n\r\n").encode())
        return int(not sock.recv(256).startswith(b"HTTP/1.1 200 "))


def main():
    configure_logging()
    role, = sys.argv[1:]
    sys.argv[1:] = []
    os.environ.update(POSTGRES_HOST="db", POSTGRES_PORT="5432", POSTGRES_DB="salon")
    pulse = Path("/pulse/ok")
    if role == "ready":
        return ready()
    if role in ("fresh", "heartbeat"):
        path = pulse if role == "heartbeat" else Path("/metrics/current")
        return int(not 0 <= time.time() - path.stat().st_mtime < 120)
    if role in ("migrate", "check", "inspect", "bootstrap"):
        os.environ["MIGRATION_PASSWORD"] = secret("migration")
        if role == "bootstrap":
            from app.modules.platform.bootstrap import main as initialize
            os.environ["PLATFORM_TOTP_KEY"] = secret("totp")
            return initialize()
        if role == "inspect":
            from scripts.vault_report import main as report
            os.environ.update(BOT_VAULT_KEY=secret("vault"), BOT_VAULT_DIR="/vault")
            return report()
        from alembic import command
        from alembic.config import Config
        config = Config("alembic.ini")
        if role == "migrate":
            command.upgrade(config, "head")
        command.check(config)
    elif role == "monitor":
        from deploy.collector import collect
        collect(secret("monitor"), pulse)
    elif role == "api":
        serve_api(configure(role))
    elif role == "scheduler":
        from app import maintenance
        configure(role)
        pulse.unlink(missing_ok=True)
        return maintenance.main(heartbeat=pulse.touch)
    else:
        raise ValueError


if __name__ == "__main__":
    raise SystemExit(main())
