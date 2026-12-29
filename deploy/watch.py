"""Независимая проверка с хоста. Вывод и код выхода для системы оповещений."""
import http.client
import json
import os
import shutil
import sys
import time
from pathlib import Path


def snapshot(data, now):
    if not 0 <= now - data["at"] < 120:
        return ["нет свежих данных"]
    warnings = []
    if not 0 <= now - data["heartbeat"] < 120:
        warnings.append("heartbeat")
    for field in ("unknown", "stale", "paused"):
        if data[field]:
            warnings.append(field)
    for name in ("bot", "contact"):
        queue = data["queues"][name]
        for field, threshold in dict(pending=1000, age=300, failed=0, uncertain=0, limited=0).items():
            if queue[field] > threshold:
                warnings.append(f"{name}.{field}")
    return warnings


def probe(domain):
    for host, path, expected in ((domain, "/", 204), ("register." + domain, "/health/ready", 200)):
        conn = http.client.HTTPSConnection(host, timeout=6)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            if response.status != expected or (expected == 200 and
                    json.loads(response.read(256)) != {"status": "ok"}):
                return False
        finally:
            conn.close()
    return True


def local(root, docker_root):
    now = time.time()
    try:
        path = root / "metrics/current"
        warnings = snapshot(json.loads(path.read_text()), now)
        if not 0 <= time.time() - path.stat().st_mtime < 120:
            warnings = ["нет свежих данных"]
    except (OSError, ValueError, TypeError, KeyError):
        warnings = ["нет свежих данных"]
    try:
        latest = max(p.stat().st_mtime for p in (root / "backups").glob("*/manifest.age")
                     if p.stat().st_size and (p.parent / "db.age").stat().st_size
                     and (p.parent / "vault.age").stat().st_size)
        if not 0 <= now - latest < 26 * 3600:
            warnings.append("возраст копии")
    except (ValueError, OSError):
        warnings.append("нет копии")
    for path in (root, docker_root):
        try:
            disk = shutil.disk_usage(path)
            if disk.free < max(2**30, disk.total // 10):
                warnings.append("мало места")
        except OSError:
            warnings.append("нет данных о диске")
    return warnings


def main():
    warnings = []
    if sys.argv[1:] != ["--local"]:
        try:
            if not probe(os.environ["BASE_DOMAIN"]):
                warnings.append("HTTPS")
        except Exception:
            warnings.append("HTTPS")
    if sys.argv[1:] != ["--external"]:
        warnings += local(Path(os.environ["STATE"]), os.getenv("DOCKER_ROOT", "/var/lib/docker"))
    for name in warnings:
        print("ALERT", name)
    return int(bool(warnings))


if __name__ == "__main__":
    raise SystemExit(main())
