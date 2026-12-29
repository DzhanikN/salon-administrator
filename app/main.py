from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from cryptography.fernet import Fernet

from starlette.exceptions import HTTPException

from app.core.observability import configure_logging
from app.core.perimeter import Perimeter
from app.core.config import Settings
from app.core.database import build_engine
from app.modules.bots import api as bots
from app.modules.bots.adapters import Max, ProviderError, Telegram
from app.modules.bots.service import Bots
from app.modules.bots.vault import Vault
from app.modules.bookings import account as account_visits, api as bookings
from app.modules.clients import account, api as clients
from app.modules.delivery.queue import Delivery
from app.modules.platform import api as platform
from app.health import router
from app.modules.companies import api as companies
from app.modules.catalog import api as catalog
from app.modules.calendar import api as calendar
from app.modules.access import api as access, registration, team
from app.modules.access.security import Failure, failure_response, invalid_input
from app.modules.delivery.email import TestMailbox


def create_app(settings: Settings | None = None, mail: TestMailbox | None = None,
               *, server_logging: bool = False) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if server_logging:
            configure_logging()
        config = app.state.config = settings or Settings()
        app.state.production = config.app_env == "production"
        app.state.base_domain = config.base_domain
        rates = None
        app.state.attempts = build_engine(config, counter=True)
        app.state.bots = None
        if app.state.production and config.bot_vault_dir and config.bot_vault_key:
            vault = Vault(config.bot_vault_dir, config.bot_vault_key.get_secret_value())
            rates = build_engine(config, counter=True)
            app.state.bots = Bots(config.base_domain, vault, {"telegram": Telegram(rates), "max": Max(rates)})
        delivery = app.state.delivery = Delivery(config, mail)
        app.state.mail = delivery.mail
        app.state.guest_key = delivery.otp_key
        app.state.guest_channels = delivery.channels
        app.state.platform = None
        if config.platform_password and config.platform_totp_key:
            app.state.cipher = Fernet(config.platform_totp_key.get_secret_value().encode())
            app.state.platform = build_engine(config, platform=True)
        engine = build_engine(config)
        app.state.engine = engine
        try:
            yield
        finally:
            engine.dispose()
            app.state.attempts.dispose()
            if rates is not None:
                rates.dispose()
            if app.state.platform is not None:
                app.state.platform.dispose()

    app = FastAPI(title="Salon Administrator", version="0.9.0", lifespan=lifespan)
    app.add_middleware(Perimeter)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        codes = {404: "not_found", 405: "method_not_allowed"}
        response = failure_response(request, Failure(exc.status_code, codes.get(exc.status_code, "http_error")))
        for key, value in (exc.headers or {}).items():
            if key.lower() in {"allow", "retry-after", "www-authenticate"}:
                response.headers[key] = value
        return response

    app.include_router(bots.router)
    app.add_exception_handler(ProviderError, bots.provider_error)
    app.include_router(router)
    app.include_router(platform.router)
    app.include_router(platform.business)
    app.include_router(clients.router)
    app.include_router(account.router)
    app.include_router(account_visits.router)
    app.include_router(bookings.router)
    app.include_router(companies.router)
    app.include_router(catalog.public)
    app.include_router(catalog.business)
    app.include_router(calendar.public)
    app.include_router(calendar.business)
    app.include_router(registration.router)
    app.include_router(access.router)
    app.include_router(team.router)
    app.add_exception_handler(Failure, failure_response)
    app.add_exception_handler(RequestValidationError, invalid_input)
    app.add_exception_handler(companies.CompanyNotFound, companies.not_found)
    return app


app = create_app(server_logging=True)
