"""Сетевые транспорты в тестах должны быть подменены до соединения."""

import smtplib
from http.client import HTTPSConnection

import pytest


@pytest.fixture(autouse=True)
def no_provider_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Запрещено подключение к реальному поставщику")

    monkeypatch.setattr(HTTPSConnection, "connect", forbidden)
    monkeypatch.setattr(smtplib.SMTP, "connect", forbidden)
