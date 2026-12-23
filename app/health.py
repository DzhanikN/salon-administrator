from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/health", tags=["health"])


class Health(BaseModel):
    status: Literal["ok", "unavailable"]


@router.get("/live")
async def live() -> Health:
    return Health(status="ok")


@router.get("/ready", responses={503: {"model": Health}})
def ready(request: Request, response: Response) -> Health:
    try:
        with request.app.state.engine.connect() as connection:
            if connection.scalar(text("SELECT 1")) == 1:
                return Health(status="ok")
    except SQLAlchemyError:
        pass

    response.status_code = 503
    return Health(status="unavailable")
