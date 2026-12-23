from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app.core.config import Settings
from app.core.database import build_engine
from app.health import router
from app.modules.companies import api as companies
from app.modules.catalog import api as catalog
from app.modules.calendar import api as calendar
from app.modules.access import api as access, registration
from app.modules.access.security import Failure, failure_response, invalid_input
from app.modules.delivery.email import EmailDelivery, TestMailbox


def create_app(settings: Settings | None = None, mail: EmailDelivery | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings()
        app.state.base_domain = config.base_domain
        if config.app_env not in {"development", "test"}:
            if mail is None or isinstance(mail, TestMailbox):
                raise RuntimeError(
                    "Production requires a real email delivery adapter. TestMailbox is disabled."
                )
        app.state.mail = mail if mail is not None else TestMailbox()
        engine = build_engine(config)
        app.state.engine = engine
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Salon Administrator", version="0.1.0", lifespan=lifespan)
    app.include_router(router)
    app.include_router(companies.router)
    app.include_router(catalog.public)
    app.include_router(catalog.business)
    app.include_router(calendar.public)
    app.include_router(calendar.business)
    app.include_router(registration.router)
    app.include_router(access.router)
    app.add_exception_handler(Failure, failure_response)
    app.add_exception_handler(RequestValidationError, invalid_input)
    app.add_exception_handler(companies.CompanyNotFound, companies.not_found)
    return app


app = create_app()
