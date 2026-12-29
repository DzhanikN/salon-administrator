from ipaddress import ip_address
from time import monotonic
from uuid import uuid4

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request

from app.core.domains import label_from_host
from app.core.observability import access, request_id
from app.modules.access.security import Failure, failure_response

HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}
METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
DOCS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


def trusted_https(scope, config):
    # Uvicorn, --no-proxy-headers. Только сокет в закрытом каталоге Nginx/API.
    if scope.get("server") != (config.proxy_socket, None) or scope.get("client") is not None:
        return False
    headers = Headers(scope=scope)
    if headers.getlist("x-forwarded-proto") != ["https"]:
        return False
    try:
        host, = headers.getlist("host")
        source, = headers.getlist("x-forwarded-for")
        label_from_host(host, config.base_domain)
        address = str(ip_address(source))
    except ValueError:
        return False
    scope.update(scheme="https", client=(address, 0))
    return True


class Perimeter:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        start = monotonic()
        rid = uuid4()
        scope.setdefault("state", {})["request_id"] = rid
        token = request_id.set(str(rid))
        status = None
        secure = failed = False

        async def respond(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers.update(HEADERS)
                headers["X-Request-ID"] = str(rid)
                if status >= 400:
                    headers["Cache-Control"] = "no-store"
                if headers.get("content-type", "").startswith("application/json"):
                    headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'"
                if secure:
                    headers["Strict-Transport-Security"] = "max-age=31536000"
            await send(message)

        async def reject(code, reason):
            response = failure_response(Request(scope), Failure(code, reason))
            await response(scope, receive, respond)

        try:
            config = scope["app"].state.config
            if config.app_env == "production":
                secure = trusted_https(scope, config)
                if scope["path"].rstrip("/") in DOCS:
                    return await reject(404, "not_found")
                if not secure:
                    return await reject(400, "invalid_request")
            await self.app(scope, receive, respond)
        except Exception:
            failed = True
            if status is None:
                await reject(500, "internal_error")
            else:
                # После начала ответа нельзя отправить другой статус.
                raise RuntimeError("Response interrupted") from None
        finally:
            try:
                method = scope["method"]
                log = access.error if failed else access.info
                log("request", extra=dict(
                    request_id=str(rid), method=method if method in METHODS else "OTHER",
                    route=getattr(scope.get("route"), "path", "unmatched"),
                    status=status, failed=failed, duration_ms=round((monotonic() - start) * 1000, 2)))
            finally:
                request_id.reset(token)
