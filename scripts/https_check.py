"""Изолированный Linux-стенд CI после frontend_demo. Никаких внешних отправок."""

import http.client
import json
import logging
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import uvicorn
from fastapi import Request
from fastapi.responses import HTMLResponse
from playwright.sync_api import sync_playwright

from app.core.config import Settings
from app.core.observability import configure_logging
from app.main import create_app
from app.modules.delivery.queue import Delivery
from scripts.frontend_demo import check_settings

MINT = "mint.salon.test"
IRIS = "iris.salon.test"
PORT = 8443
ORIGIN = f"https://{MINT}:{PORT}"
OTHER = f"https://{IRIS}:{PORT}"


def checks(context, delivery, marker, pin):
    def call(path, *, sni=MINT, method="GET", **headers):
        conn = http.client.HTTPSConnection(sni, PORT, context=context, timeout=5)
        conn.sock = context.wrap_socket(socket.create_connection(("127.0.0.1", PORT), 5),
                                        server_hostname=sni)
        try:
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    forged = {"Forwarded": "for=192.0.2.1", "X-Forwarded-For": "192.0.2.2",
              "X-Forwarded-Host": IRIS, "X-Forwarded-Proto": "http",
              "X-Forwarded-Extra": marker, "Authorization": marker, "Cookie": "x="+marker}
    status, headers, body = call("/transport", **forged)
    assert status == 200 and json.loads(body) == ["127.0.0.1", "https", MINT + ":8443", False]
    assert "Strict-Transport-Security" in headers
    for host in (IRIS, "bad.example", "a.b.salon.test", MINT + ":80"):
        assert call("/health/live", Host=host)[0] == 400
    plain = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
    plain.request("GET", "/health/live", headers={"Host": MINT, "X-Forwarded-Proto": "https"})
    response = plain.getresponse()
    assert response.status == 400 and not response.getheader("Strict-Transport-Security")
    plain.close()
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert call(path)[0] == 404
    for host, name in [(MINT, "Мята"), (IRIS, "Ирис")]:
        assert json.loads(call("/api/v1/public/profile", sni=host, **forged)[2])["name"] == name
    status, headers, body = call(f"/fail/{marker}?q={marker}", **forged)
    assert status == 500 and headers["X-Request-ID"] == json.loads(body)["request_id"]
    assert marker.encode() not in body

    def receive(ticket):
        messages = delivery.channels["email"].messages
        for _ in range(100):
            if messages:
                break
            time.sleep(.02)
        message = messages[-1]
        assert ticket == {"challenge_id": str(message.challenge_id)}
        return message.code.get_secret_value()

    return browser_checks(call, receive, marker, pin, ORIGIN, OTHER)


def browser_checks(call, receive, marker, pin, origin, other, *, mock_page=False):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=[
            "--no-proxy-server", "--host-resolver-rules=MAP *.salon.test 127.0.0.1",
            "--ignore-certificate-errors-spki-list=" + pin])
        page = browser.new_page()
        if mock_page:
            page.route("**/browser", lambda route: route.fulfill(
                content_type="text/html", body="<!doctype html><title>CI</title>"))
        page.goto(origin + "/browser")

        def fetch(path, method="GET", data=None, headers=None):
            return page.evaluate("""async ([path,method,data,headers]) => {
                const r = await fetch('/api/v1/client/'+path, {method, headers,
                    body: data ? JSON.stringify(data) : undefined});
                return [r.status, r.status===204 ? null : await r.json()];
            }""", [path, method, data, headers or {"Content-Type": "application/json"}])

        status, ticket = fetch("challenges", "POST", {"email": "browser@example.org"})
        assert status == 202
        code = receive(ticket)
        status, login = fetch("sessions", "POST", dict(ticket, code=code))
        assert status == 200 and "__Host-client" not in page.evaluate("document.cookie")
        cookie, = page.context.cookies()
        assert cookie["domain"] == MINT and cookie["name"] == "__Host-client"
        assert cookie["secure"] and cookie["httpOnly"] and cookie["path"] == "/"
        page.reload()
        status, me = fetch("me")
        assert status == 200 and me["csrf_token"] == login["csrf_token"]
        assert fetch("sessions/current", "DELETE")[0] == 403
        assert fetch("sessions/current", "DELETE", headers={"X-CSRF-Token": marker})[0] == 403
        raw = "__Host-client=" + cookie["value"]
        csrf = {"X-CSRF-Token": login["csrf_token"]}
        assert call("/api/v1/client/sessions/current", method="DELETE",
                    Origin=other, Cookie=raw, **csrf)[0] == 403
        page.goto(other + "/browser")
        assert not page.context.cookies(other) and fetch("me")[0] == 401
        assert call("/api/v1/client/me", sni=IRIS, Cookie=raw)[0] == 401
        page.goto(origin + "/browser")
        assert fetch("sessions/current", "DELETE", headers=csrf)[0] == 204
        assert fetch("me")[0] == 401
        browser.close()
        return [marker, code, cookie["value"], login["csrf_token"]]


def main():
    config = Settings()
    check_settings(config)
    delivery = Delivery(config)
    marker = secrets.token_hex()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        uds = str(root / "api.sock")
        app = create_app(Settings(app_env="production", proxy_socket=uds))

        @app.get("/transport")
        def transport(request: Request):
            return [request.client.host, request.url.scheme, request.headers["host"],
                    any(k in request.headers for k in ("forwarded", "x-forwarded-host", "x-forwarded-extra"))]

        @app.get("/browser")
        def browser():
            return HTMLResponse("<!doctype html><title>CI</title>")

        @app.get("/fail/{value}")
        def fail(value: str):
            logging.getLogger("sqlalchemy.engine").error("SQL %s", value)
            raise RuntimeError(value)

        conf = Path("deploy/nginx.conf").read_text().replace("/run/salon", directory)
        conf = conf.replace("listen 443", "listen 127.0.0.1:8443").replace(":443)?", ":8443)?")
        (root / "nginx.conf").write_text(conf)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=*.salon.test", "-addext", "subjectAltName=DNS:*.salon.test",
                        "-keyout", "key.pem", "-out", "cert.pem"], cwd=root, check=True,
                       stderr=subprocess.DEVNULL)
        pin = subprocess.check_output("openssl x509 -in cert.pem -pubkey -noout | "
                                      "openssl pkey -pubin -outform DER | openssl dgst -sha256 -binary | "
                                      "openssl base64", cwd=root, shell=True, text=True).strip()
        context = ssl.create_default_context(cafile=str(root / "cert.pem"))
        server = uvicorn.Server(uvicorn.Config(app, uds=uds, proxy_headers=False, access_log=False,
                                               log_config=None, loop="asyncio", http="h11"))
        thread = threading.Thread(target=server.run, daemon=True)
        with (root / "output").open("w+") as output, patch("app.main.Delivery", return_value=delivery):
            with patch("sys.stderr", output):
                original = sys.excepthook
                configure_logging()
                sys.excepthook = original
            thread.start()
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            nginx = subprocess.Popen(["nginx", "-p", directory, "-c", str(root / "nginx.conf"),
                                      "-g", "daemon off;", "-e", "stderr"], stdout=output, stderr=output)
            try:
                for _ in range(100):
                    if (root / "nginx.pid").exists():
                        break
                    time.sleep(.05)
                forbidden = checks(context, delivery, marker, pin)
            finally:
                nginx.terminate()
                nginx.wait(timeout=10)
                server.should_exit = True
                thread.join(10)
            output.seek(0)
            logs = output.read()
            assert "/fail/{value}" in logs and all(value not in logs for value in forbidden)
    print("OK HTTPS, proxy, isolation, Chromium, CSRF, safe logs")


if __name__ == "__main__":
    main()
