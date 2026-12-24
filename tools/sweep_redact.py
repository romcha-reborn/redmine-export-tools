#!/usr/bin/env python3
"""Финальный свип: маскирует в wiki_md значения, которые реестр (seclib/secrets.jsonl)
опознал как секреты, но конвертер не поймал в силу другой формулировки.

Правила отбора щадящие: маскируются только «похожие на секрет» значения
(есть цифра/спецсимвол/смешанный регистр, длина >= 6), которые не являются
обычными словами и не совпадают с именем собственного ключа.

    python3 tools/sweep_redact.py            # применить
    python3 tools/sweep_redact.py --check    # только посчитать, ничего не менять
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECLIB = ROOT / "seclib" / "secrets.jsonl"
WIKI_MD = ROOT / "wiki_md"
REDACTED = "<redacted>"

# Общие слова, которые не считаем секретом даже при совпадении из реестра.
GENERIC_STOPWORDS = (
    "support", "smtp", "through", "every", "phrase", "file", "admin", "root", "user", "test",
    "example", "default", "none", "null", "true", "false",
)

# Слова вашего проекта, которые нельзя маскировать (имена/бренды/домены).
# Задаются файлом allowlist.txt в корне проекта — по одному слову на строку.
def load_allowlist() -> list[str]:
    p = ROOT / "allowlist.txt"
    if not p.exists():
        return []
    words = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.append(line.lower())
    return words


ALLOWLIST = load_allowlist()

STOPWORDS = re.compile(
    r"(?i)^(?:необязательный|обязательный|значение|пароль|логин|адрес|сервер|сервис|клиент|пользователь|"
    r"подключение|настройка|данные|ключ|токен|секрет|доступ|пример|тест|true|false|none|null|"
    r"clienttoken|publickey|privatekey|partnerkey|partnerpassword|"
    r"secret|token|password|pass|admin|root|support|default)$"
)


def is_allowed_word(v: str) -> bool:
    """Слово из allowlist или общее слово — его не маскируем."""
    vl = v.strip().lower()
    if vl in GENERIC_STOPWORDS:
        return True
    return any(vl == w or vl in w for w in ALLOWLIST)


def looks_secret(v: str) -> bool:
    v = v.strip()
    if len(v) < 6 or len(v) > 120:
        return False
    if STOPWORDS.match(v):
        return False
    if re.search(r"[а-яё]{4,}", v, re.I) and not re.search(r"\d", v):
        return False                       # обычные русские слова
    if " " in v and not re.search(r"\d", v):
        return False
    if re.fullmatch(r"[a-z_]+", v):
        return False                       # snake_case идентификатор, не пароль
    if re.fullmatch(r"[A-Za-z]+", v) and v.lower() in ("redacted",):
        return False
    return bool(re.search(r"[\d!@#$%^&*+=~(){}:;,.?/\\|-]", v) or re.search(r"[a-z][A-Z]|[A-Z][a-z]+[A-Z]", v))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--min-len", type=int, default=6)
    args = ap.parse_args()

    SECRET_KEY = re.compile(r"(?i)парол|password|passwd|pass$|pwd$|secret|token|api.?key|private.?key|"
                            r"auth|ключ|credential")

    if not SECLIB.exists():
        raise SystemExit(
            f"Нет {SECLIB}. Сначала соберите реестр секретов:\n"
            "    python3 tools/extract_secrets.py\n"
            "(перед этим нужны невычищенные страницы: см. docstring extract_secrets.py)"
        )

    values = []
    for line in SECLIB.open(encoding="utf-8"):
        it = json.loads(line)
        v = (it.get("value") or "").strip()
        if it.get("type") == "pem-private-key":
            continue
        key = it.get("key") or ""
        # значение из явной «пароль/ключ»-колонки/строки — маскируем, даже если оно из одних букв,
        # но только короткое (<= 20) — общие слова и слова из allowlist.txt не трогаем
        explicit = (bool(SECRET_KEY.search(key))
                    or it.get("type", "").startswith(("table:парол", "table:password", "table:pass", "login%password", "login/password", "user-password-phrase", "pass")))
        if looks_secret(v) or (explicit and 4 <= len(v) <= 20 and not v.startswith(("<", "http")) and not is_allowed_word(v)):
            values.append(v)
    # уникальные, длинные раньше
    values = sorted(set(values), key=len, reverse=True)
    print(f"значений-кандидатов к свипу: {len(values)}")

    if args.check:
        files = list(WIKI_MD.glob("*/pages/*.md"))
        hits = 0
        for f in files:
            t = f.read_text(encoding="utf-8")
            for v in values:
                if v in t:
                    hits += t.count(v)
        print("вхождений в wiki_md:", hits)
        return

    total = 0
    changed_files = 0
    per_value = Counter()
    pattern = re.compile("|".join(re.escape(v) for v in values)) if values else None
    for f in WIKI_MD.glob("*/pages/*.md"):
        t = f.read_text(encoding="utf-8")
        if not pattern:
            break
        def repl(m: re.Match) -> str:
            nonlocal total
            total += 1
            per_value[m.group(0)] += 1
            return REDACTED
        new = pattern.sub(repl, t)
        if new != t:
            f.write_text(new, encoding="utf-8")
            changed_files += 1
    print(f"заменено {total} вхождений в {changed_files} файлах")
    for v, n in per_value.most_common(10):
        print(f"  {v[:4]}… × {n}")


if __name__ == "__main__":
    main()
