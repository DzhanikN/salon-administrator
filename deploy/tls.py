"""Сначала проверяем пару на работающем Nginx, затем выбираем её для старта."""
import http.client
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding


def dc(*args):
    return subprocess.check_output(
        ["docker", "compose", "-f", "compose.production.yaml", *args], text=True
    ).strip()


def stage(directory, source, domain):
    cert = directory / "cert.pem"
    key = directory / "key.pem"
    shutil.copyfile(source / "fullchain.pem", cert)
    shutil.copyfile(source / "privkey.pem", key)
    leaf = x509.load_pem_x509_certificate(cert.read_bytes())
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    names = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
    if not {domain, "*." + domain} <= names:
        raise ValueError("SAN")
    # OpenSSL проверяет соответствие приватного ключа первому сертификату цепочки.
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key, password=b"")
    for args in (["x509", "-in", cert, "-noout", "-checkend", "86400"],
                 ["verify", "-purpose", "sslserver", "-untrusted", cert, cert]):
        subprocess.run(["openssl", *args], check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    config = directory / "pair.conf"
    prefix = f"/tls/{directory.name}"
    config.write_text(f"ssl_certificate {prefix}/cert.pem;\nssl_certificate_key {prefix}/key.pem;\n")
    for path in (cert, key, config, directory):
        os.chown(path, 0, 10002)
        path.chmod(0o750 if path == directory else 0o440)
    return leaf.public_bytes(Encoding.DER)


def confirm(domain, expected):
    address = os.getenv("BIND_IP") or "127.0.0.1"
    if address == "0.0.0.0":
        address = "127.0.0.1"
    context = ssl.create_default_context()
    deadline = time.monotonic() + 15
    failure = "timeout"
    consecutive = 0
    while time.monotonic() < deadline:
        matched = False
        conn = http.client.HTTPSConnection(domain, timeout=2, context=context)
        try:
            with socket.create_connection((address, 443), timeout=2) as raw:
                conn.sock = context.wrap_socket(raw, server_hostname=domain)
                if conn.sock.getpeercert(binary_form=True) == expected:
                    conn.request("GET", "/")
                    status = conn.getresponse().status
                    matched = status == 204
                    failure = f"HTTP {status}"
                else:
                    failure = "certificate mismatch"
        except ssl.SSLCertVerificationError as exc:
            failure = f"verify {exc.verify_code}"
        except (OSError, http.client.HTTPException) as exc:
            failure = type(exc).__name__
        finally:
            conn.close()
        # После HUP старые и новые процессы ненадолго принимают соединения вместе.
        consecutive = consecutive + 1 if matched else 0
        if consecutive == 5:
            return
        time.sleep(0.25)
    print(f"TLS probe failed ({failure})", file=sys.stderr)
    raise RuntimeError("HTTPS")


def select_pair(name):
    dc("exec", "-T", "nginx", "sh", "/start.sh", "select", name)


def reload_nginx(domain, expected):
    dc("exec", "-T", "nginx", "sh", "-c", "kill -HUP 1")
    confirm(domain, expected)


def apply(root, source, domain):
    current = root / "current"
    directory = Path(tempfile.mkdtemp(prefix="pair-", dir=root))
    pending = root / (directory.name + ".next")
    selected = reloading = committed = False
    try:
        expected = stage(directory, source, domain)
        pending.symlink_to(directory.name)
        if dc("ps", "-q", "--status", "running", "nginx"):
            previous = x509.load_pem_x509_certificate((current / "cert.pem").read_bytes())
            selected = True
            select_pair(directory.name)
            dc("exec", "-T", "nginx", "nginx", "-t", "-e", "/dev/null", "-c", "/tmp/nginx.conf")
            reloading = True
            reload_nginx(domain, expected)
        else:
            # До первого запуска проверяем тем же образом, без публикации порта.
            dc("run", "-T", "--rm", "--no-deps", "nginx", "check", directory.name)
        pending.replace(current)
        committed = True
    finally:
        # После успешного rename сигнал может прийти до присваивания committed.
        # При отказе записи на диске сначала восстанавливаем include в tmpfs.
        if not committed and current.resolve() != directory.resolve():
            if selected:
                select_pair("current")
                if reloading:
                    reload_nginx(domain, previous.public_bytes(Encoding.DER))
            pending.unlink(missing_ok=True)
            shutil.rmtree(directory)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(1))
    try:
        apply(Path(os.environ["STATE"]) / "tls", Path(os.environ["RENEWED_LINEAGE"]),
              os.environ["BASE_DOMAIN"].lower())
    except Exception:
        sys.exit("Ошибка применения TLS. Проверьте прежний сертификат и состояние Nginx.")
