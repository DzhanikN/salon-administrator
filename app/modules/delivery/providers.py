"""Синхронный транспорт платформы. Диагностика провайдера не покидает адаптер."""

import json
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from http.client import HTTPException, HTTPSConnection
from typing import Literal, Protocol
from urllib.parse import urlencode

from app.modules.delivery.email import Email
from app.modules.delivery.guest import Verification

Outcome = Literal["accepted", "temporary", "failed", "uncertain"]
Message = Email | Verification


class Provider(Protocol):
    def send(self, message: Message) -> Outcome: ...


def content(message):
    if isinstance(message, Email) and message.purpose == "subscription":
        end = datetime.fromisoformat(message.token.get_secret_value())
        return message.recipient, "Срок подписки истекает", (
            f"Подписка {message.host} действует до {end:%d.%m.%Y %H:%M} UTC. "
            "Чтобы продолжать принимать новые записи, продлите подписку.")
    if isinstance(message, Verification):
        return message.recipient.get_secret_value(), "Подтверждение контакта", (
            f"Код подтверждения: {message.code.get_secret_value()}. Действует 5 минут. "
            "Никому не сообщайте код.")
    title, minutes = {
        "register": ("Подтверждение регистрации", 30),
        "invite": ("Приглашение в компанию", 1440),
        "reset": ("Восстановление пароля", 15),
    }[message.purpose]
    # Фрагмент не передаётся серверу при открытии ссылки.
    link = f"https://{message.host}/#{message.purpose}={message.token.get_secret_value()}"
    return message.recipient, title, (
        f"{title} · {message.host}\n{link}\n"
        f"Срок действия с момента запроса — {minutes} мин. "
        "Если вы не отправляли запрос, проигнорируйте письмо.")


class SMTP:
    def __init__(self, config):
        self.config = config

    def send(self, message: Message) -> Outcome:
        cfg = self.config
        recipient, subject, body = content(message)
        mail = EmailMessage()
        mail["To"], mail["From"], mail["Subject"] = recipient, cfg.smtp_from, subject
        mail.set_content(body)
        started = False
        smtp = None
        try:
            smtp = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=cfg.delivery_timeout,
                                     context=ssl.create_default_context())
            smtp.login(cfg.smtp_user, cfg.smtp_password.get_secret_value())
            started = True
            return "failed" if smtp.send_message(mail) else "accepted"
        except smtplib.SMTPRecipientsRefused as exc:
            return "temporary" if all(400 <= code < 500 for code, _ in exc.recipients.values()) else "failed"
        except smtplib.SMTPResponseException as exc:
            return "temporary" if 400 <= exc.smtp_code < 500 else "failed"
        except ssl.SSLCertVerificationError:
            return "failed"
        except (OSError, ValueError):
            return "uncertain" if started else "temporary"
        finally:
            if smtp:
                smtp.close()


class SmsRu:
    def __init__(self, config):
        self.config = config

    def send(self, message: Verification) -> Outcome:
        cfg = self.config
        number = message.recipient.get_secret_value().removeprefix("+")
        body = urlencode({"api_id": cfg.sms_ru_api_id.get_secret_value(), "to": number,
                          "from": cfg.sms_ru_sender, "json": 1,
                          "msg": f"Код подтверждения: {message.code.get_secret_value()}. Не сообщайте его."})
        conn = HTTPSConnection("sms.ru", timeout=cfg.delivery_timeout, context=ssl.create_default_context())
        started = False
        try:
            conn.connect()
            started = True
            conn.request("POST", "/sms/send", body,
                         {"Content-Type": "application/x-www-form-urlencoded"})
            response = conn.getresponse()
            if response.status == 429:
                return "temporary"
            if response.status != 200:
                return "failed" if 400 <= response.status < 500 and response.status != 408 else "uncertain"
            data = json.loads(response.read(65536))
            if data.get("status") == "ERROR":
                return "failed"
            if data["status"] != "OK" or data["status_code"] != 100:
                return "uncertain"
            item = data["sms"][number]
            if item.get("status") == "ERROR":
                return "failed"
            if item["status"] == "OK" and item["status_code"] == 100 and item["sms_id"]:
                return "accepted"
            return "uncertain"
        except ssl.SSLCertVerificationError:
            return "failed"
        except (HTTPException, OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return "uncertain" if started else "temporary"
        finally:
            conn.close()
