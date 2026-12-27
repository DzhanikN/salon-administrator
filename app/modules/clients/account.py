"""Вход и текущая сессия добровольного кабинета компании."""

import hmac
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response
from fastapi.security import APIKeyCookie
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.modules.access.api import host, private, tenant_db
from app.modules.access.schemas import Body
from app.modules.access.security import Failure, clock, digest, failure_response, throttle
from app.modules.clients.api import Code, Destination, Ticket, consume_code, send_code, verified_client
from app.modules.clients.models import Account, AccountSession, Client
from app.modules.companies.api import Error, Tenant

PREFIX = "/api/v1/client"
LIFETIME = timedelta(days=30)
router = APIRouter(
    prefix=PREFIX, tags=["client"], dependencies=[Depends(private)],
    responses={code: {"model": Error} for code in (400, 401, 403, 404, 422, 429, 503)},
)
cookie = APIKeyCookie(name="__Host-client", scheme_name="ClientCookie", auto_error=False,
                      description="В test/development имя cookie — client_session.")


class SessionInfo(Body):
    expires_at: datetime
    csrf_token: str


class Profile(SessionInfo):
    contact: str
    registered_at: datetime


def require_origin(request: Request):
    if len(request.headers.getlist("origin")) != 1:
        raise Failure(403, "csrf_failed")


def same_origin(request: Request, origin: str = Header(description="Точный origin компании."),
                _=Depends(require_origin)):
    host(request)  # Единственный допустимый Host, включая проверку порта.
    scheme = "https" if request.app.state.production else request.url.scheme
    expected = f"{scheme}://{request.headers['host'].lower()}"
    if origin != expected:
        raise Failure(403, "csrf_failed")


def cookie_name(request: Request):
    return "__Host-client" if request.app.state.production else "client_session"


def csrf(token: str) -> str:
    return digest("client-csrf:" + token)


def current(request: Request, tenant: Tenant = tenant_db,
            secure_cookie: str | None = Depends(cookie)) -> AccountSession:
    token = secure_cookie if request.app.state.production else request.cookies.get("client_session")
    if not token:
        raise Failure(401, "invalid_session")
    session = tenant.session.scalar(select(AccountSession).where(
        AccountSession.company_id == tenant.company_id,
        AccountSession.digest == digest(token), ~AccountSession.revoked,
    ).with_for_update(read=request.method != "DELETE"))
    if not session or clock(tenant.session) >= session.expires_at:
        raise Failure(401, "invalid_session")
    return session


def require_csrf(request: Request, _=Depends(same_origin)):
    if len(request.headers.getlist("x-csrf-token")) != 1:
        raise Failure(403, "csrf_failed")


def writable(request: Request, session: AccountSession = Depends(current),
             _=Depends(require_csrf), x_csrf_token: str = Header(
                 description="Токен текущей сессии из ответа входа или профиля.")) -> AccountSession:
    expected = csrf(request.cookies[cookie_name(request)])
    if not hmac.compare_digest(expected.encode(), x_csrf_token.encode()):
        raise Failure(403, "csrf_failed")
    return session


def contact_of(tenant: Tenant, session: AccountSession) -> str:
    return tenant.session.get(Client, (tenant.company_id, session.client_id)).contact


@router.post("/challenges", status_code=202, dependencies=[Depends(same_origin)])
def challenge(request: Request, tasks: BackgroundTasks, body: Destination,
              tenant: Tenant = tenant_db) -> Ticket:
    """Регистрация или вход. Повтор заменяет код для этого контакта."""
    throttle(request, "account-send", f"{host(request)}:{body.contact}")
    return send_code(request, tasks, tenant, body.contact, "account")


@router.post("/sessions", dependencies=[Depends(same_origin)], response_model=SessionInfo)
def login(request: Request, response: Response, body: Code, tenant: Tenant = tenant_db):
    """Однократная проверка кода. Первый вход создаёт кабинет. Cookie действует 30 суток."""
    throttle(request, "account-verify")
    result = consume_code(request.app.state.guest_key, tenant, body, "account")
    if isinstance(result, Failure):
        return failure_response(request, result)
    client_id = open_account(tenant, result)
    db = tenant.session
    now = clock(db)
    token = secrets.token_urlsafe(32)
    expires = now + LIFETIME
    db.add(AccountSession(company_id=tenant.company_id, client_id=client_id,
                          digest=digest(token), expires_at=expires))
    response.set_cookie(cookie_name(request), token, max_age=int(LIFETIME.total_seconds()),
                        secure=request.app.state.production, httponly=True, samesite="strict", path="/")
    return SessionInfo(expires_at=expires, csrf_token=csrf(token))


def open_account(tenant: Tenant, verified_contact: str):
    client_id = verified_client(tenant, verified_contact)
    db = tenant.session
    now = clock(db)
    db.execute(insert(Account).values(
        company_id=tenant.company_id, client_id=client_id, created_at=now,
    ).on_conflict_do_nothing())
    return client_id


@router.get("/me")
def profile(request: Request, session: AccountSession = Depends(current),
            tenant: Tenant = tenant_db) -> Profile:
    """Только собственный профиль и CSRF-токен текущей сессии."""
    account = tenant.session.get(Account, (tenant.company_id, session.client_id))
    return Profile(contact=contact_of(tenant, session), registered_at=account.created_at,
                   expires_at=session.expires_at, csrf_token=csrf(request.cookies[cookie_name(request)]))


@router.delete("/sessions/current", status_code=204)
def logout(request: Request, response: Response, session: AccountSession = Depends(writable)):
    """Отозвать текущую сессию. После выхода прежняя cookie даёт 401."""
    session.revoked = True
    response.delete_cookie(cookie_name(request), path="/", secure=request.app.state.production,
                           httponly=True, samesite="strict")
