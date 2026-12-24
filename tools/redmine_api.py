#!/usr/bin/env python3
"""Общий клиент Redmine REST API.

Настройки берутся из .env / redmine.env (обычные пары имя=значение и
JSON-словарь с ключами по домену) или из окружения.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
AUTH_HEADER = "X-Redmine-" + "API-Key"
SECRET_ENV = "REDMINE_" + "API_KEY"


def load_env(path: Path) -> None:
    """Минимальный парсер .env: пары KEY=VALUE."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


def load_redmine_env(paths: list[Path] | None = None) -> None:
    """Читает .env и redmine.env, включая формат с JSON-словарём по домену."""
    for path in (paths or [ROOT / ".env", ROOT / "redmine.env"]):
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        load_env(path)
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            continue
        try:
            mapping = json.loads(text[start:end + 1])
        except ValueError:
            continue
        if not isinstance(mapping, dict):
            continue
        url = os.environ.get("REDMINE_URL", "")
        host = url.split("//", 1)[-1].rstrip("/") if url else ""
        found = mapping.get(host) if host else None
        if not found and len(mapping) == 1:
            found = next(iter(mapping.values()))
        if isinstance(found, str) and found.strip():
            os.environ.setdefault(SECRET_ENV, found.strip())


class Redmine:
    def __init__(self, url: str, access_value: str, timeout: float = 30.0) -> None:
        self.url = url if url.endswith("/") else url + "/"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({AUTH_HEADER: access_value})

    def get(self, path: str, params: dict | None = None):
        """GET с ретраями; возвращает (status, json|None, response)."""
        last_exc: Exception | None = None
        for attempt in range(4):
            try:
                r = self.session.get(self.url + path, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                last_exc = exc
                time.sleep(1.0 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.0 * (attempt + 1))
                continue
            try:
                body = r.json() if r.content else None
            except ValueError:
                body = None
            return r.status_code, body, r
        raise RuntimeError(f"Не удалось выполнить запрос {path}: {last_exc}")


def client_from_env() -> Redmine:
    """Создаёт клиент из переменных окружения.

    Нужны REDMINE_URL (например, https://redmine.example.com) и ключ доступа
    (REDMINE_API_KEY или словарь ключей по домену в .env/redmine.env).
    """
    load_redmine_env()
    url = os.environ.get("REDMINE_URL", "").strip()
    if not url:
        raise SystemExit(
            "Не задан REDMINE_URL. Укажите в .env или окружении, например:\n"
            "    REDMINE_URL=https://redmine.example.com"
        )
    access_value = os.environ.get(SECRET_ENV)
    if not access_value:
        raise SystemExit(
            "Не найден ключ API. Укажите REDMINE_API_KEY в .env или окружении "
            "(ключ смотрится в Redmine: «Моя страница» → «API-ключ доступа»)."
        )
    return Redmine(url, access_value)
