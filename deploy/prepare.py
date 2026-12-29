"""Первичная генерация файлов вне репозитория на Linux от root."""
import base64
import os
import secrets
import sys
from pathlib import Path


def main():
    os.umask(0o077)
    root = Path(sys.argv[1]).resolve()
    if root.is_relative_to(Path(__file__).resolve().parents[1]):
        raise SystemExit("Укажите новый каталог вне проекта")
    root.mkdir(mode=0o700)
    for name, uid in (("app", 10001), ("platform", 10001), ("migration", 10003),
                      ("monitor", 10004), ("postgres", 999), ("vault", 10001),
                      ("totp", 10001), ("delivery", 10001), ("otp", 10001),
                      ("channels", 10001)):
        path = root / name
        path.write_text("{}" if name == "channels" else
                        base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
        shared = name in ("app", "platform", "migration", "monitor")
        os.chown(path, uid, 999 if shared else uid)
        path.chmod(0o440 if shared else 0o400)
    for name, uid in (("tls", 10002), ("metrics", 10004), ("backups", 0)):
        (root / name).mkdir(mode=0o700)
        os.chown(root / name, uid, uid)


if __name__ == "__main__":
    main()
