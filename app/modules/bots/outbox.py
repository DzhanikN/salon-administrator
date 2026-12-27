"""Обработка зафиксированных ответов тестовым транспортом без сетевых вызовов."""

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.modules.bots.models import Connection, Dialog, Reply
from app.modules.companies.api import bind_company


def deliver_next(engine, company_id, connection_id, user_id, transport):
    """Отдельная транзакция. При сбое повторить с тем же идентификатором ответа."""
    with Session(engine) as db, db.begin():
        if db.scalar(text("SELECT public.resolve_bot(:id)"), {"id": connection_id}) != company_id:
            return False
        bind_company(db, company_id)
        connection = db.scalar(select(Connection).where(
            Connection.company_id == company_id, Connection.id == connection_id
        ).with_for_update(read=True))
        if not connection:
            return False
        dialog = db.get(Dialog, (company_id, connection_id, user_id), with_for_update=True)
        if not dialog:
            return False
        row = db.scalar(select(Reply).where(
            Reply.company_id == company_id, Reply.connection_id == connection_id,
            Reply.user_id == user_id, Reply.generation == dialog.generation, ~Reply.sent,
            Reply.phase == "ready", Reply.appointment_id.is_(None), ~Reply.payload.op("?")("callback_id"),
        ).order_by(Reply.id).limit(1).with_for_update())
        if not row:
            return False
        transport(row.id, connection.channel, connection.bot_id, row.chat_id, row.payload)
        row.sent = True
        row.phase = "sent"
        return True
