"""Проверка DNS-имён на границе HTTP и реестра."""

import re

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESERVED = frozenset({
    "www", "api", "admin", "platform", "auth", "app", "register",
    "static", "assets", "mail", "support", "status", "docs", "cdn",
})


def normalize_slug(value: str) -> str:
    slug = value.lower()
    if not value.isascii() or not LABEL.fullmatch(slug) or slug in RESERVED:
        raise ValueError("Invalid or reserved subdomain")
    return slug


def normalize_domain(value: str) -> str:
    if not value.isascii() or len(value) > 253:
        raise ValueError("Invalid base domain")
    domain = value.lower()
    if not all(LABEL.fullmatch(part) for part in domain.split(".")):
        raise ValueError("Invalid base domain")
    return domain


def label_from_host(host: str, base_domain: str) -> str:
    name, separator, port = host.partition(":")
    if separator and (not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535):
        raise ValueError("Invalid port")
    label, _, suffix = normalize_domain(name).partition(".")
    if suffix != base_domain:
        raise ValueError("Unexpected domain")
    return label


def slug_from_host(host: str, base_domain: str) -> str:
    return normalize_slug(label_from_host(host, base_domain))
