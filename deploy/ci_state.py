"""Только на закрытом стенде CI. Сопоставление содержимого без вывода секретов."""
import hashlib
import secrets
import sys
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import build_engine
from app.modules.bots.vault import Vault
from deploy.runtime import secret


def seed(db, vault, cid, number):
    hook = uuid4()
    ref = vault.put(db, hook, secrets.token_urlsafe(), secrets.token_hex())
    db.execute(text("INSERT INTO bot_connection VALUES (:hook,:cid,'telegram',:n,:ref,1)"),
               dict(hook=hook, cid=cid, n=number, ref=ref))
    db.execute(text("INSERT INTO bot_dialog VALUES (:cid,:hook,1,NULL,'{}',gen_random_uuid(),NULL)"),
               dict(cid=cid, hook=hook))
    db.execute(text("""
        INSERT INTO bot_reply(company_id,connection_id,user_id,generation,chat_id,payload,phase,due_at)
        SELECT :cid,:hook,1,gen_random_uuid(),1,'{}',p,
               CASE WHEN p='ready' THEN now()+interval '1 day' ELSE now()-interval '1 day' END
        FROM unnest(ARRAY['ready','uncertain']) p
    """), dict(cid=cid, hook=hook))


def main(mode):
    cfg = Settings(postgres_host="db", postgres_db="salon", postgres_port=5432,
                   postgres_password=secret("app"))
    assert cfg.base_domain == "salon.test"
    vault = Vault("/vault", secret("vault"))
    engine = build_engine(cfg)
    digest = hashlib.sha256()
    for number, slug in enumerate(("mint", "iris"), 1):
        with Session(engine) as db, db.begin():
            assert not db.scalar(text("SELECT count(*) FROM appointment"))
            cid = db.scalar(text("SELECT resolve_company(:slug)"), dict(slug=slug))
            db.execute(text("SELECT set_config('app.company_id',:cid,true)"), dict(cid=str(cid)))
            if mode == "seed":
                seed(db, vault, cid, number)
            visit = db.execute(text("SELECT id,company_id,status,version,starts_at FROM appointment")).one()
            assert visit.company_id == cid and visit.status == "confirmed"
            hook, ref = db.execute(text("SELECT id,secret_ref FROM bot_connection")).one()
            rows = db.execute(text("SELECT id,phase,attempts FROM bot_reply ORDER BY id")).all()
            assert [r.phase for r in rows] == [
                "uncertain" if mode == "restore" else "ready", "uncertain"]
            assert not any(r.attempts for r in rows)
            assert db.scalar(text("SELECT count(*) FROM contact_delivery WHERE state='accepted'")) >= 2
            digest.update(repr((visit, hook, ref, vault.get(hook, ref), [r.id for r in rows])).encode())
    print(digest.hexdigest())


main(sys.argv[1])
