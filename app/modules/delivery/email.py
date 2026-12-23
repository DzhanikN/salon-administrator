from collections import deque
from dataclasses import dataclass
from typing import Protocol

from pydantic import SecretStr


@dataclass(frozen=True)
class Email:
    recipient: str
    purpose: str
    host: str
    token: SecretStr


class EmailDelivery(Protocol):
    def send(self, message: Email) -> None: ...


class TestMailbox:
    """Только для локальных проверок. Нет дискового хранилища и HTTP-доступа."""

    def __init__(self) -> None:
        self.messages: deque[Email] = deque(maxlen=100)

    def send(self, message: Email) -> None:
        self.messages.append(message)
