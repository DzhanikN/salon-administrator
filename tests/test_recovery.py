import os
import secrets
import shutil
import subprocess
from threading import Event
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.database import build_engine
from app.maintenance import serve
from app.modules.bots.adapters import Telegram
from app.modules.bots.service import Bots
from app.modules.bots.vault import Vault
from scripts.vault_report import report
from tests.owner_support import admin, client, create
from tests.test_bots import Fake
from tests.test_db_migrations import assert_forced, migrator, pytestmark
from tests.test_maintenance import due


def utility(engine, program, *args):
    url = engine.url
    subprocess.run([program, "-w", "-h", url.host, "-p", str(url.port), "-U", url.username,
                    "-d", url.database, *args], check=True,
                   env={**os.environ, "PGPASSWORD": url.password})


@pytest.fixture
def snapshot(client, admin, tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    key = Fernet.generate_key().decode()
    vault = Vault(str(root), key)
    companies = {}
    for number in (1, 2):
        slug, _ = create(client)
        due(admin, slug, 1)
        hook = uuid4()
        with Session(admin) as db, db.begin():
            cid = db.scalar(text("SELECT resolve_company(:slug)"), dict(slug=slug))
            ref = vault.put(db, hook, secrets.token_urlsafe(), secrets.token_hex())
            db.execute(text("INSERT INTO bot_connection VALUES (:hook,:cid,'telegram',:n,:ref,1)"),
                       dict(hook=hook, cid=cid, n=number, ref=ref))
            db.execute(text("""
                INSERT INTO bot_dialog VALUES (:cid,:hook,1,NULL,'{}',gen_random_uuid(),NULL)
            """), dict(cid=cid, hook=hook))
            db.execute(text("""
                INSERT INTO bot_reply(company_id,connection_id,user_id,generation,chat_id,payload,phase,sent)
                SELECT :cid,:hook,1,gen_random_uuid(),1,'{}',p,p='sent'
                FROM unnest(ARRAY['ready','leased','sending','sent','uncertain']) p
            """), dict(cid=cid, hook=hook))
            db.execute(text("""
                INSERT INTO contact_delivery(id,company_id,kind,channel,payload,expires_at,due_at,state,attempts)
                SELECT gen_random_uuid(),:cid,'reset','email',
                    CASE WHEN s IN ('ready','sending') THEN :payload END,
                    now()+interval '1 hour',now(),s,1
                FROM unnest(ARRAY['ready','sending','accepted','uncertain']) s
            """), dict(cid=cid, payload=vault.cipher.encrypt(secrets.token_bytes())))
            companies[slug] = cid, hook, ref
    assert report(admin, vault)["checked"] == 2
    with Session(admin) as db:
        vault.put(db, hook, secrets.token_urlsafe(), secrets.token_hex())
        assert report(admin, vault) == {"busy": 1}
        db.rollback()
    archive = tmp_path / "copy.dump"
    utility(admin, "pg_dump", "-Fc", "-f", archive)
    restored = shutil.copytree(root, tmp_path / "restored")
    return archive, Vault(str(restored), key), companies, client.app.state.delivery


def test_restore(snapshot, migrator):
    archive, vault, companies, delivery = snapshot
    utility(migrator, "pg_restore", "--no-owner", "--single-transaction", archive)
    for _ in range(2):
        utility(migrator, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-f", "scripts/recovery.sql")
    with migrator.begin() as db:
        for table in ("member", "bot_connection", "contact_delivery", "bot_reply",
                      "registration", "subscription_outbox", "guest_session", "account_session", "login_session"):
            assert_forced(db, table)
        assert db.scalar(text("""
            SELECT count(*) FROM pg_policies WHERE schemaname='public'
            AND policyname IN ('lookup','purge_expired') AND roles=ARRAY[current_user]
        """)) == 5
        assert db.scalar(text("""
            SELECT bool_and(proowner=current_user::regrole)
            FROM pg_proc WHERE pronamespace='public'::regnamespace AND prosecdef
        """))
    runtime = build_engine(Settings())
    platform = build_engine(Settings(), platform=True)
    try:
        with platform.begin() as db:
            assert not db.scalar(text("SELECT has_table_privilege(current_user,'member','SELECT')"))
        with runtime.begin() as db:
            assert not db.scalar(text("SELECT count(*) FROM member"))
            assert not db.scalar(text("SELECT has_table_privilege(current_user,'company','SELECT')"))
            for slug, (cid, hook, ref) in companies.items():
                assert db.scalar(text("SELECT resolve_bot(:id)"), dict(id=hook)) == cid
                db.execute(text("SELECT set_config('app.company_id',:cid,true)"), dict(cid=str(cid)))
                assert db.scalars(text("SELECT company_id FROM member")).all() == [cid]
                assert sorted(db.scalars(text("SELECT state FROM contact_delivery"))) == [
                    "accepted", "uncertain", "uncertain", "uncertain"]
                assert sorted(db.scalars(text("SELECT phase FROM bot_reply"))) == ["sent"] + ["uncertain"] * 4
        fake = Fake(Telegram())
        bots = Bots("example.test", vault, {"telegram": fake})
        before = len(delivery.mail.messages)
        for _ in range(2):
            assert serve(runtime, delivery, bots, Event(), once=True) == 0
        assert not fake.sent and not fake.answers
        assert len(delivery.mail.messages) == before
    finally:
        runtime.dispose()
        platform.dispose()
    assert report(migrator, vault) == dict(checked=2, missing=0, invalid=0, unreferenced=0)
    extra = vault.root / uuid4().hex
    extra.write_bytes(secrets.token_bytes())
    (vault.root / ref.hex).write_bytes(secrets.token_bytes())
    assert report(migrator, vault) == dict(checked=2, missing=0, invalid=1, unreferenced=1)
    assert extra.exists()
    (vault.root / ref.hex).unlink()
    assert report(migrator, vault)["missing"] == 1
