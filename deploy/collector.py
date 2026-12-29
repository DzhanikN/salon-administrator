"""Снимок обновляется атомарно только после успешного чтения."""
import json
import signal
import time
from pathlib import Path
from threading import Event

import psycopg


def sample(password, pulse):
    with psycopg.connect(host="db", dbname="salon", user="salon_monitor",
                         password=password, connect_timeout=4,
                         options="-c statement_timeout=10000 -c default_transaction_read_only=on") as db:
        data, = db.execute("SELECT telemetry.snapshot()").fetchone()
    data.update(at=time.time(), heartbeat=pulse.stat().st_mtime)
    return data


def collect(password, pulse):
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    temporary = Path("/metrics/next")
    while not stop.is_set():
        try:
            temporary.write_text(json.dumps(sample(password, pulse)))
            temporary.replace("/metrics/current")
        except Exception:
            print("ALERT нет свежих данных")
        stop.wait(20)
