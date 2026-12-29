"""Через TLS регистрирует обе компании при уже работающем планировщике."""
import os
import secrets
import ssl
import subprocess
import time
from types import SimpleNamespace

import httpx
from pydantic import SecretStr

from scripts.frontend_demo import API, SALONS, command, prepare, storefront
from scripts.https_check import IRIS, MINT, browser_checks


class Mail:
    number = 0

    def receive(self, ticket=None):
        self.number += 1
        for _ in range(60):
            result = subprocess.run(["docker", "exec", "smtp", "cat", f"/tmp/mail{self.number}"],
                                    check=False, capture_output=True, text=True)
            if result.returncode == 0:
                return result.stdout
            time.sleep(.25)
        raise TimeoutError("Нет письма от планировщика")

    @property
    def messages(self):
        return [SimpleNamespace(token=SecretStr(self.receive()))]


class HTTPS:
    def __init__(self, client, mail):
        self.app = SimpleNamespace(state=SimpleNamespace(mail=mail))
        self.client = client

    def request(self, method, url, **kwargs):
        return self.client.request(method, url.replace("http:", "https:").replace(":8000", ""), **kwargs)


def main():
    mail = Mail()
    marker = secrets.token_hex()
    context = ssl.create_default_context(cafile=os.environ["TEST_CA"])
    with httpx.Client(verify=context, trust_env=False) as client:
        def call(path, *, sni=MINT, method="GET", **headers):
            response = client.request(method, "https://" + sni + path, headers=headers)
            return response.status_code, response.headers, response.content

        assert call("/", sni="salon.test")[0] == 204
        assert call("/health/ready", Host=IRIS)[0] == 400
        assert call("/docs")[0] == 404
        for salon in SALONS:
            api = API(HTTPS(client, mail), salon.slug)
            team = prepare(api, salon)
            ids, _, slots = storefront(api, salon, team.monday)
            headers = team.owner | command()
            data = dict(ids, starts_at=slots[0]["starts_at"], client_name="Демо", in_person=True)
            path = "/business/appointments"
            visit = api.call("POST", path, 201, headers=headers, json=data).json()
            assert api.call("POST", path, 201, headers=headers, json=data).json() == visit
            assert visit["status"] == "confirmed"
        status, headers, body = call("/api/v1/public/profile?q=" + marker,
                                     **{"X-Forwarded-Host": IRIS, "Forwarded": "host=" + IRIS,
                                        "X-Forwarded-Proto": "http", "X-Forwarded-For": marker})
        assert status == 200 and "Strict-Transport-Security" in headers and "Мята".encode() in body
        forbidden = browser_checks(call, mail.receive, marker, os.environ["PIN"],
                                   "https://" + MINT, "https://" + IRIS, mock_page=True)
        logs = subprocess.check_output(["docker", "compose", "-f", "compose.production.yaml", "logs"],
                                       stderr=subprocess.STDOUT)
        assert not any(token.encode() in logs for token in forbidden)
        assert mail.number == 7
    print("OK HTTPS, registration, scheduler discovery, SMTP TLS, replay, Chromium, CSRF, safe logs")


if __name__ == "__main__":
    main()
