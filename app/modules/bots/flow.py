"""Общий диалог. Переход выбирается только из последнего экрана в БД."""

import secrets
from datetime import date, datetime, time, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.modules.access.security import Failure, clock, throttle
from app.modules.bookings import service
from app.modules.bookings.state import Create, Reschedule
from app.modules.bots.notifications import Selection, preferences, forget
from app.modules.bots.models import Connection, Dialog, Reply
from app.modules.calendar.service import available_slots
from app.modules.catalog.models import Branch, Service, Staff
from app.modules.catalog.queries import catalog_rows, detail, offerings
from app.modules.clients.account import open_account
from app.modules.clients.api import Code, Destination, consume_code, send_code
from app.modules.clients.models import AccountSession
from app.modules.subscriptions.service import require_access

PAGE = 7
DAY = timedelta(days=1)
STATUS = {"confirmed": "Подтверждена", "pending": "Ожидает подтверждения",
          "cancelled": "Отменена", "expired": "Резерв истёк",
          "completed": "Завершена", "no_show": "Неявка"}


def reset(db, row):
    forget(db, row)
    row.client_id = None
    row.generation = uuid4()
    row.state = {}


def unlink(tenant, client_id, channel):
    connection = select(Connection.id).where(
        Connection.company_id == tenant.company_id, Connection.channel == channel)
    for row in tenant.session.scalars(select(Dialog).where(
        Dialog.company_id == tenant.company_id, Dialog.client_id == client_id,
        Dialog.connection_id.in_(connection)).order_by(Dialog.user_id).with_for_update()):
        reset(tenant.session, row)


def advance(tenant, connection_id, event, request, tasks):
    db = tenant.session
    identity = dict(company_id=tenant.company_id, connection_id=connection_id, user_id=event.user_id)
    db.execute(insert(Dialog).values(**identity, state={}, generation=uuid4()).on_conflict_do_nothing())
    row = db.get(Dialog, identity, with_for_update=True)
    state = row.state
    now = clock(db)

    def respond(payload):
        if event.callback_id:
            db.add(Reply(**identity, generation=row.generation, chat_id=event.chat_id,
                         payload={"callback_id": event.callback_id}))
        db.add(Reply(**identity, generation=row.generation, chat_id=event.chat_id, payload=payload))

    if event.callback is not None:
        action = state.get("actions", {}).get(event.callback)
        if (not action or event.chat_id != state["chat"]
                or now.timestamp() >= state["until"]):
            respond(dict(text="Кнопка устарела. Откройте /start.", buttons=[]))
            return
    else:
        action = ["input", {}]
    flow = Flow(tenant, row, now)
    try:
        with db.begin_nested():
            flow.step(*action, event.text, request, tasks)
    except Failure as error:
        if error.status >= 500 and error.code not in ("delivery_unavailable", "sms_unavailable"):
            raise
        message = {
            "sms_limit": "Лимит SMS исчерпан. Укажите email.",
            "sms_unavailable": "SMS недоступны. Укажите email.",
            "delivery_unavailable": "Доставка писем сейчас недоступна.",
            "too_many_attempts": "Лимит запросов исчерпан. Попробуйте позже.",
            "trial_expired": "Онлайн-запись временно недоступна.",
            "subscription_expired": "Онлайн-запись временно недоступна.",
            "change_deadline": "Срок изменения записи прошёл.",
            "quote_changed": "Стоимость или длительность изменилась. Выберите услугу заново.",
            "slot_taken": "Время уже занято. Выберите другое время.",
        }.get(error.code, "Данные изменились. Начните заново.")
        flow.home(message)
    row.state = dict(screen=flow.screen, data=flow.data, actions=flow.actions,
                     until=(now + timedelta(minutes=30)).timestamp(), chat=event.chat_id)
    payload = dict(text=flow.title, buttons=flow.buttons)
    if flow.result:
        payload["visit"] = flow.result
    respond(payload)


class Flow:
    def __init__(self, tenant, row, now):
        self.tenant, self.row, self.now = tenant, row, now
        self.db = tenant.session
        self.result = None
        self.screen = row.state.get("screen", "start")
        self.data = dict(row.state.get("data", {}))

    def show(self, screen, title, back=None):
        self.screen, self.title = screen, title
        self.actions, self.buttons = {}, []
        if back:
            self.button("Назад", back)
            self.button("Главное меню", "home")
            self.button("Отмена", "home")

    def button(self, label, target, **values):
        key = secrets.token_urlsafe(16)
        self.actions[key] = [target, values]
        self.buttons.append(dict(text=label[:64], data=key))

    def home(self, notice=""):
        self.data = {}
        if not self.row.client_id:
            self.show("start", (notice + "\nУкажите телефон с + или email для привязки кабинета.").strip())
            return
        self.show("menu", (notice + "\nГлавное меню").strip())
        self.button("Записаться", "branch")
        self.button("Мои записи", "visits")
        self.button("Уведомления", "notifications")
        self.button("Отвязать мессенджер", "unlink")

    def link(self, value, request, tasks):
        purpose = f"link:{self.row.connection_id}:{self.row.user_id}"
        if self.screen == "code":
            try:
                # Неверная длина тоже расходует попытку. Маркер не совпадёт с цифровым кодом.
                answer = value if len(value) == 6 else "!" * 6
                code = Code(challenge_id=self.data["ticket"], code=answer)
                result = consume_code(request.app.state.guest_key, self.tenant, code, purpose)
            except (Failure, ValidationError):
                return self.home("Запросите новый код.")
            if isinstance(result, Failure):
                if result.status == 429:
                    return self.home("Попытки исчерпаны.")
                return self.show("code", "Неверный код. Повторите ввод.", "home")
            self.row.client_id = open_account(self.tenant, result)
            self.row.generation = uuid4()
            return self.home("Мессенджер привязан.")
        try:
            contact = Destination(**{"email" if "@" in value else "phone": value}).contact
        except ValidationError:
            return self.home()
        if self.row.next_code and self.now < self.row.next_code:
            return self.home("Подождите минуту перед повторным запросом.")
        throttle(request, "bot-link", f"{self.tenant.company_id}:{contact}", bot_source=purpose)
        ticket = send_code(request, tasks, self.tenant, contact, purpose)
        self.row.next_code = self.now + timedelta(minutes=1)
        self.data = {"ticket": str(ticket.challenge_id)}
        self.show("code", "Введите код из сообщения в течение 5 минут.", "home")

    def step(self, target, values, value, request, tasks):
        value = value.strip()
        if target == "home" or (target == "input" and value in ("/start", "/cancel")):
            return self.home()
        if not self.row.client_id:
            return self.link(value, request, tasks)
        if target == "unlink" or (target == "input" and value == "/unlink"):
            reset(self.db, self.row)
            return self.home("Привязка отозвана.")
        if target == "notifications":
            settings = preferences(self.tenant, self.row.client_id)
            channel = settings.selected.channel or "отключены"
            self.show("notifications", f"Уведомления — {channel}", "home")
            for item in settings.available:
                label = "Этот чат" if item.binding == self.row.generation else item.channel
                self.button(f"{label} · {str(item.binding)[:8]}", "select", **item.model_dump(mode="json"))
            self.button("Отключить", "select", channel=None)
            return
        if target == "select":
            preferences(self.tenant, self.row.client_id, Selection(**values))
            return self.home("Настройки сохранены.")
        # Только в памяти на время блокировки привязки. Cookie и сессия в БД не создаются.
        self.actor = AccountSession(company_id=self.tenant.company_id, client_id=self.row.client_id,
                                    expires_at=self.now + timedelta(minutes=1))
        if target == "input" and self.screen == "date":
            try:
                day = date.fromisoformat(value)
                if not 2 <= day.year <= 9997:
                    raise ValueError
            except ValueError:
                return self.choose_time("date", 0)
            target, values = "time", {"day": day.isoformat()}
        if target == "input":
            return self.home()
        values = values.copy()
        offset = values.pop("offset", 0)
        self.data.update(values)
        if target == "visits":
            return self.visits(offset)
        if target in ("card", "cancel", "commit"):
            return self.visit_action(target)
        require_access(self.tenant, self.now)
        if target in ("branch", "service", "staff"):
            return self.catalog(target, offset)
        self.choose_time(target, offset)

    def page(self, choices, offset):
        if not choices:
            self.title += "\nНет доступных вариантов."
        if offset:
            self.button("Предыдущие", self.screen, offset=offset - PAGE)
        for label, target, data in choices[:PAGE]:
            self.button(label, target, **data)
        if len(choices) > PAGE:
            self.button("Далее", self.screen, offset=offset + PAGE)

    def catalog(self, target, offset):
        filters = {}
        if target == "branch":
            self.data = {}
            model, title, back, key, next_step = Branch, "Выберите филиал", "home", "branch_id", "service"
        elif target == "service":
            filters["branch_id"] = UUID(self.data["branch_id"])
            model, title, back, key, next_step = Service, "Выберите услугу", "branch", "service_id", "staff"
        else:
            filters.update(branch_id=UUID(self.data["branch_id"]), service_id=UUID(self.data["service_id"]))
            model, title, back, key, next_step = Staff, "Выберите мастера", "service", "staff_id", "date"
        rows = catalog_rows(self.tenant, model, public=True, **filters)
        self.show(target, title, back)
        self.page([(r["name"], next_step, {key: str(r["id"])}) for r in rows[offset:]], offset)

    def visit(self):
        return service.get(self.tenant, self.actor, UUID(self.data["visit"]))

    def zone(self, branch):
        return ZoneInfo(detail(self.tenant, Branch, branch)["timezone"])

    def describe(self, branch, service_id, staff, start, price):
        names = [detail(self.tenant, model, key)["name"]
                 for model, key in ((Branch, branch), (Service, service_id), (Staff, staff))]
        local = start.astimezone(self.zone(branch))
        return " · ".join(names) + f"\n{local:%d.%m.%Y %H:%M %z} · {price // 100},{price % 100:02} ₽"

    def visits(self, offset):
        self.data = {}
        rows = service.account_visits(self.tenant, self.actor, "future", PAGE + 1, offset)
        self.show("visits", "Мои записи", "home")
        self.page([(f"{v.starts_at.astimezone(self.zone(v.branch_id)):%d.%m.%Y %H:%M} · {STATUS[v.status]}",
                    "card", {"visit": str(v.id)}) for v in rows], offset)

    def visit_action(self, target):
        if target == "commit":
            return self.commit()
        v = self.visit()
        self.data = dict(visit=str(v.id), version=v.version, branch_id=str(v.branch_id),
                         service_id=str(v.service_id), staff_id=str(v.staff_id))
        title = self.describe(v.branch_id, v.service_id, v.staff_id, v.starts_at, v.price_kopecks)
        if target == "cancel":
            self.show("cancel", "Отменить запись?\n" + title, "card")
            self.button("Подтвердить отмену", "commit", operation="cancel")
        else:
            self.show("card", title + "\n" + STATUS[v.status], "visits")
            if v.status in ("confirmed", "pending"):
                self.button("Перенести", "date")
                self.button("Отменить запись", "cancel")

    def choose_time(self, target, offset):
        d = self.data
        branch, service_id, staff = (UUID(d[k]) for k in ("branch_id", "service_id", "staff_id"))
        zone = self.zone(branch)
        moving = self.visit() if "visit" in d else None
        if target == "date":
            today = self.now.astimezone(zone).date()
            self.show("date", "Выберите дату или введите ГГГГ-ММ-ДД", "card" if moving else "staff")
            days = [today + DAY * n for n in range(offset, offset + PAGE + 1)]
            return self.page([(f"{day:%d.%m.%Y}", "time", {"day": day.isoformat()}) for day in days], offset)
        if target == "time":
            start = datetime.combine(date.fromisoformat(d["day"]), time(), zone)
            slots = available_slots(self.tenant, branch, staff, service_id, start, start + 2 * DAY,
                                    moving=moving)
            self.show("time", f"Выберите время · {zone}", "date")
            choices = []
            for slot in slots:
                local = slot.starts_at.astimezone(zone)
                if local.date() == start.date() and (not moving or moving.starts_at != slot.starts_at):
                    choices.append((f"{local:%H:%M %z}", "review", {"start": slot.starts_at.isoformat()}))
            return self.page(choices[offset:], offset)
        offer = moving or self.db.execute(offerings(self.tenant, True, branch, service_id, staff)).one_or_none()
        if not offer:
            raise Failure(404, "not_found")
        d["quote"] = [offer.price_kopecks, offer.duration_minutes]
        title = self.describe(branch, service_id, staff, datetime.fromisoformat(d["start"]), offer.price_kopecks)
        self.show("review", title + f" · {offer.duration_minutes} мин", "time")
        self.button("Подтвердить", "commit", operation="reschedule" if moving else "create")

    def commit(self):
        d = self.data
        op = d["operation"]
        if op == "create":
            body = Create(branch_id=d["branch_id"], staff_id=d["staff_id"],
                          service_id=d["service_id"], starts_at=d["start"])
            visit = service.create(self.tenant, self.actor, body, uuid4(), bot_reply=True, quote=tuple(d["quote"]))
        else:
            body = Reschedule(starts_at=d["start"]) if op == "reschedule" else None
            visit = service.change(self.tenant, self.actor, UUID(d["visit"]), d["version"], uuid4(), op, body, bot_reply=True)
        if not visit:
            return self.home("Резерв истёк.")
        self.result = [str(visit.id), visit.version, visit.status]
        notice = STATUS[visit.status]
        if visit.confirmation_deadline:
            deadline = visit.confirmation_deadline.astimezone(self.zone(visit.branch_id))
            notice += f" до {deadline:%d.%m %H:%M %z}"
        self.home(notice)
