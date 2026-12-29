"""Снимок обновляется атомарно только после успешного чтения."""
import json
import time
from pathlib import Path

import psycopg


def sample(password, pulse):
    with psycopg.connect(host="db", dbname="salon", user="salon_monitor",
                         password=password, connect_timeout=4,
                         options="-c statement_timeout=10000 -c default_transaction_read_only=on") as db:
        data, = db.execute("SELECT telemetry.snapshot()").fetchone()
    data.update(at=time.time(), heartbeat=pulse.stat().st_mtime)
    return data


def collect(password, pulse):
    temporary = Path("/metrics/next")
    while True:
        try:
            temporary.write_text(json.dumps(sample(password, pulse)))
            temporary.replace("/metrics/current")
        except Exception:
            print("ALERT нет свежих данных")
        time.sleep(20)
