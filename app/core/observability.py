"""На выходе процесса разрешены только известные события без текста исключений."""

import json
import logging
import sys
import threading
from contextvars import ContextVar
from datetime import datetime, timezone

request_id = ContextVar("request_id", default=None)
access = logging.getLogger("app.http")
access.setLevel(logging.INFO)


class SafeFormatter(logging.Formatter):
    def format(self, record):
        data = dict(ts=datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                    level=record.levelname, request_id=request_id.get(), event="diagnostic")
        if record.name == access.name and record.msg == "request":
            data.update(event="request", request_id=record.request_id, method=record.method,
                        route=record.route, status=record.status, duration_ms=record.duration_ms,
                        failed=record.failed)
        elif record.name in {"app.maintenance", "app.modules.bots.adapters",
                             "app.modules.bots.vault", "__main__"}:
            # События с фиксированными форматами и контролируемыми аргументами.
            if record.msg in (
                "Ошибка обслуживания %s", "Ошибка обхода", "Bot vault cleanup required",
                "Bot reserve failed bucket=%s", "Bot requires manual recovery bucket=%s seconds=%s",
                "Bot receipt failed bucket=%s attempt=%d pause=%d",
            ):
                data.update(event=record.getMessage())
        return json.dumps(data, ensure_ascii=False)


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(force=True, handlers=[handler], level=logging.WARNING)
    logging.raiseExceptions = False
    logging.captureWarnings(True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "sqlalchemy", "psycopg"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
        logger.setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").disabled = True
    # В том числе отказ при старте CLI и необработанные ошибки потоков.
    def fatal(*_):
        logging.error("fatal")
    sys.excepthook = threading.excepthook = fatal
