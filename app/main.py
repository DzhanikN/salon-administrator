from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import Settings
from app.core.database import build_engine
from app.health import router
from app.modules.companies import api as companies


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = settings or Settings()
        app.state.base_domain = config.base_domain
        engine = build_engine(config)
        app.state.engine = engine
        try:
            yield
        finally:
            engine.dispose()

    app = FastAPI(title="Salon Administrator", version="0.1.0", lifespan=lifespan)
    app.include_router(router)
    app.include_router(companies.router)
    app.add_exception_handler(companies.CompanyNotFound, companies.not_found)
    return app


app = create_app()
