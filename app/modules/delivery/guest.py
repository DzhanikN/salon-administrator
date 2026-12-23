from collections import deque
from dataclasses import dataclass
from uuid import UUID

from pydantic import SecretStr


@dataclass(frozen=True)
class Verification:
    challenge_id: UUID
    recipient: SecretStr
    code: SecretStr


class TestChannel:
    """Изолированный приёмник одного канала в памяти процесса."""

    def __init__(self):
        self.messages: deque[Verification] = deque(maxlen=100)

    def send(self, message: Verification):
        self.messages.append(message)
