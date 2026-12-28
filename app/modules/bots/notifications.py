"""Настройки доставки и постановка событий зафиксированной версии визита."""

from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import Field, field_validator
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.modules.access.schemas import Body
from app.modules.access.security import Failure, clock
from app.modules.bots.models import Choice, Connection, Dialog, Policy, Reply

DEFAULT = [24, 2]


class Intervals(Body):
    hours: list[Annotated[int, Field(strict=True, ge=1, le=720)]] = Field(max_length=8)

    @field_validator("hours")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Duplicate interval")
        return sorted(value, reverse=True)


class Selection(Body):
    channel: Literal["telegram", "max"] | None
    binding: UUID | None = None


class Preferences(Body):
    selected: Selection
    available: list[Selection]


def policy(user, body=None):
    user.require("admin")
    db, cid = user.tenant.session, user.tenant.company_id
    if body is not None:
        stmt = insert(Policy).values(company_id=cid, hours=body.hours, changed_at=func.clock_timestamp())
        db.execute(stmt.on_conflict_do_update(
            index_elements=[Policy.company_id],
            set_=dict(hours=body.hours, changed_at=func.clock_timestamp()),
            where=Policy.hours != stmt.excluded.hours))
    row = db.get(Policy, cid, populate_existing=True)
    return Intervals(hours=row.hours if row else DEFAULT)


def forget(db, dialog):
    if dialog and dialog.client_id:
        db.execute(delete(Choice).where(
            Choice.company_id == dialog.company_id, Choice.client_id == dialog.client_id,
            Choice.generation == dialog.generation))


def preferences(tenant, client, body=None):
    db, cid = tenant.session, tenant.company_id
    query = select(Dialog, Connection.channel).join(Connection, Connection.id == Dialog.connection_id).where(
        Dialog.company_id == cid, Connection.company_id == cid, Dialog.client_id == client
    ).order_by(Connection.channel, Dialog.user_id)
    if body is not None:
        if body.channel is None:
            if body.binding:
                raise Failure(422, "invalid_binding")
            db.execute(delete(Choice).where(Choice.company_id == cid, Choice.client_id == client))
        else:
            target = query.where(Connection.channel == body.channel)
            if body.binding:
                target = target.where(Dialog.generation == body.binding)
            matches = db.scalars(target.with_for_update(of=Dialog, read=True)).all()
            if len(matches) != 1:
                raise Failure(409, "binding_required")
            row = matches[0]
            values = dict(connection_id=row.connection_id, user_id=row.user_id,
                          generation=row.generation, consent=uuid4(), chosen_at=func.clock_timestamp())
            db.execute(insert(Choice).values(company_id=cid, client_id=client, **values)
                       .on_conflict_do_update(index_elements=[Choice.company_id, Choice.client_id],
                                              set_=values, where=Choice.generation != row.generation))
    choice = db.get(Choice, (cid, client), populate_existing=True)
    available = [Selection(channel=channel, binding=d.generation) for d, channel in db.execute(query)]
    selected = next((item for item in available if choice and item.binding == choice.generation),
                    Selection(channel=None))
    return Preferences(selected=selected, available=available)


def enqueue_status(tenant, visit, action):
    if (visit.source != "online" or not visit.account_id or visit.account_id != visit.client_id
            or action not in ("created", "confirmed", "rescheduled", "cancelled", "expired")
            or action == "created" and visit.status != "confirmed"):
        return
    db = tenant.session
    choice = db.get(Choice, (tenant.company_id, visit.account_id))
    if not choice:
        return
    dialog = db.get(Dialog, (tenant.company_id, choice.connection_id, choice.user_id))
    if dialog and dialog.client_id == visit.account_id and dialog.generation == choice.generation:
        db.add(Reply(company_id=tenant.company_id, connection_id=choice.connection_id,
                     user_id=choice.user_id, generation=choice.generation, chat_id=dialog.state["chat"],
                     appointment_id=visit.id, version=visit.version, hours=0, consent=choice.consent,
                     payload={"action": action}))


def schedule(tenant, limit=100):
    """Материализуем только наступившие сроки. При простое берём ближайший к визиту."""
    tenant.session.execute(text("""
        INSERT INTO bot_reply(company_id,connection_id,user_id,generation,chat_id,
                              appointment_id,version,hours,consent,payload)
        SELECT a.company_id,d.connection_id,d.user_id,d.generation,(d.state->>'chat')::bigint,
               a.id,a.version,due.hours,c.consent,'{}'::jsonb
        FROM appointment_reminder r
        JOIN appointment a ON (a.company_id,a.id)=(r.company_id,r.appointment_id)
        JOIN appointment_history h ON (h.company_id,h.appointment_id,h.version)
            =(r.company_id,r.appointment_id,r.version)
        JOIN notification_choice c ON c.company_id=a.company_id AND c.client_id=a.account_id
        JOIN bot_dialog d ON (d.company_id,d.connection_id,d.user_id,d.generation,d.client_id)
            =(c.company_id,c.connection_id,c.user_id,c.generation,c.client_id)
        LEFT JOIN reminder_policy p ON p.company_id=a.company_id
        CROSS JOIN LATERAL (
            SELECT min(n) AS hours FROM unnest(coalesce(p.hours,ARRAY[24,2])) n
            WHERE r.starts_at - make_interval(hours=>n) BETWEEN
                greatest(h.occurred_at,c.chosen_at,p.changed_at,a.linked_at) AND :now
        ) due
        WHERE a.company_id=:cid AND a.account_id=a.client_id AND a.source='online'
          AND NOT EXISTS (SELECT FROM recovery_boundary
                          WHERE restored_at >= r.starts_at - make_interval(hours=>due.hours))
          AND r.starts_at>:now AND due.hours IS NOT NULL
          AND NOT EXISTS (
              SELECT FROM bot_reply q WHERE (q.company_id,q.appointment_id,q.version,q.hours)
                  =(a.company_id,a.id,a.version,due.hours)
          )
        ORDER BY r.starts_at,a.id LIMIT :limit
        ON CONFLICT ON CONSTRAINT reply_once DO NOTHING
    """), dict(cid=tenant.company_id, now=clock(tenant.session), limit=limit))
