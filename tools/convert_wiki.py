#!/usr/bin/env python3
"""Конвертация выгруженной вики (raw/wiki/<project>/{html,pages,files}) в Markdown.

Конвейер на каждую страницу:
  1. HTML-рендер Redmine (html/<slug>.html) → BeautifulSoup.
  2. Убираем служебные элементы (кнопки правки, якоря заголовков, TOC, скрипты).
  3. {{collapse}} → <div class="details" data-summary="…"> → Lua-фильтр → <details>.
  4. {{thumbnail}}, {{drawio}}, {{drawio_attach}} → картинки/ссылки на локальные файлы.
  5. Все ссылки переписываются на локальные (.md страницы / files/…).
  6. pandoc (html → gfm) с фильтром details.lua.
  7. Чистка: убираем неразрешённые ссылки-«новые страницы», правим пробелы.
  8. Редактирование секретов: пароли/токены/ключи заменяются на «<redacted>».

Запуск:
    python3 tools/convert_wiki.py --project myproject
    python3 tools/convert_wiki.py --project myproject --no-redact
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "raw" / "wiki"
OUT = ROOT / "wiki_md"
LUA_FILTER = ROOT / "tools" / "details.lua"
PANDOC = "pandoc"


# ----------------------------------------------------------------------------
# Утилиты
# ----------------------------------------------------------------------------

def slugify(title: str, max_len: int = 120) -> str:
    s = re.sub(r"[^\w.-]+", "_", title, flags=re.UNICODE).strip("._")
    s = re.sub(r"_{2,}", "_", s)
    return s[:max_len].rstrip("._") or "page"


def unquote_url(u: str) -> str:
    return urllib.parse.unquote(u or "")


def encode_file_href(name: str) -> str:
    """URL-кодирует имя файла для ссылки; скобки тоже надо кодировать, иначе Markdown-ссылка рвётся."""
    return urllib.parse.quote(name, safe="").replace("(", "%28").replace(")", "%29")


def rel_link(from_dir: Path, target: Path) -> str:
    """Относительная POSIX-ссылка от каталога страницы к файлу."""
    return target.relative_to(from_dir).as_posix() if target.is_relative_to(from_dir) else Path(
        "../" * 0).as_posix() + target.as_posix()


def md_path_for(project: str, slug: str) -> str:
    return f"{project}/pages/{slug}.md"


# ----------------------------------------------------------------------------
# Секреты: маскирование
# ----------------------------------------------------------------------------

# Пары «ключ — разделитель — значение»: ключевые слова и значение после них.
SECRET_KV = re.compile(
    r"(?i)(?P<key>\b(?:пароль|password|passwd|pwd|pass|[\w-]*?(?:api[_-]?key|apikey|api[-_]?kay|api-key|access[_-]?key|"
    r"secret|secret[_-]?key|token|private[ _-]?key|public[ _-]?key|client[_-]?secret|auth[_-]?key|"
    r"partner[_-]?key|partner[_-]?password|signer[_-]?key))\b)"
    r"(?P<sep>[ \t\u00a0]*(?:[:=])[ \t\u00a0]*|[ \t\u00a0]+[—–-][ \t\u00a0]+)"
    r"(?P<val>[^\s\"'«»<]{3,}|«[^»]+»|\"[^\"\n]{3,}\"|'[^'\n]{3,}'|\"[^\"\n]{3,})"
)

# «пароль:» / «pass:» на отдельной строке, а значение — на следующей непустой строке
SECRET_NEXTLINE = re.compile(
    r"(?im)(?P<head>^[ \t\u00a0]*(?:пароль|password|passwd|pwd|pass)[ \t\u00a0]*:[ \t\u00a0]*$\n+)(?P<val>[^\n]{3,80})$"
)

# Ключ в markdown-выделении (**token** = …), в бэктиках (`apiKey` = …)
SECRET_MD_BOLD = re.compile(
    r"(?i)(?P<key>\*\*|`|__)(?P<name>пароль|password|passwd|pass|api[_-]?key|apikey|api-key|access[_-]?key|"
    r"secret|secretkey|token|private[ _-]?key|public[ _-]?key|client[_-]?secret|auth[_-]?key)(?P=key)"
    r"(?P<sep>\s*[:=—–-]\s*)(?P<val>\S{4,})"
)

# «pass Example1», «пароль стоит Example1» (без двоеточия)
SECRET_PLAIN = re.compile(
    r"(?i)(?P<key>\b(?:пароль|password|passwd|pass)\s+(?:стоит|равен|это|=|—|-)\s+)(?P<val>[A-Za-z0-9_!@#$%^&*+=.,-]{4,})"
)
SECRET_PASS_SPACE = re.compile(r"(?im)(?P<key>\b(?:pass|pwd)\s+)(?P<val>[A-Za-z0-9_!@#$%^&*+=.,-]{4,})\b")

# значение в «колонке пароля» markdown-таблицы
TABLE_SECRET_HEADER = re.compile(r"(?i)парол|password|passwd|secret|токен|token")

# «логин % пароль» (Basic Auth, учётки в списках)
SECRET_PERCENT = re.compile(r"(?m)^(?P<left>[^\n%]{1,120}?)[ \t\u00a0]%[ \t\u00a0](?P<val>[^\s\u00a0%]{4,})(?=\s|$|[.,;)])")

# URL с логином/паролем: https://user:pass@host
SECRET_URL_AUTH = re.compile(r"(?P<pre>https?://)(?P<user>[^/\s:@]+):(?P<val>[^/\s@]+)@")

# «Имя пользователя — `login`, пароль — `pass`» / «логин X, пароль Y»
SECRET_USER_PASS = re.compile(
    r"(?i)(?P<pre>(?:имя пользователя|логин|login|пользователь)\s*[—–:=-]+\s*`?[\w.@\\-]{2,60}`?[^.\n]{0,40}?"
    r"парол\w*\s*[—–:=-]+\s*)`?(?P<val>[^\s`,;.]{3,60})`?"
)

# «пароль — `X`» (пароль с тире/двоеточием и значением в бэктиках)
SECRET_PASSWORD_TICK = re.compile(
    r"(?i)(?P<pre>(?:пароль|password|passwd)\s*[:=—–-]\s*)`(?P<val>[^`\n]{3,80})`"
)

# «Пароль в дефолтной инсталляции — `X`» (между словом «пароль» и значением до 60 символов)
SECRET_PASSWORD_TICK_LONG = re.compile(
    r"(?i)(?P<pre>(?:пароль|password|passwd)[^\n`]{0,60}?[:=—–-][ \t\u00a0]*)`(?P<val>[^`\n]{3,80})`"
)

# «- Пароль Example1» / «пароль X» — значение после слова без разделителя
SECRET_PASSWORD_WORD = re.compile(
    r"(?im)(?P<pre>^[\s>*\-—•]*парол[ья]?[ \t\u00a0]+)(?P<val>[^\s\u00a0\n`«»\"'<>:,;()]{4,60})\s*$"
)

# после ключа — зачёркнутое (`~~...~~`)
SECRET_STRIKE = re.compile(
    r"(?i)(?P<key>password|passwd|pwd|pass|пароль|token|secret|api[_-]?key)\s*(?P<sep>[:=])\s*"
    r"~~(?P<tick>`?)(?P<val>[^~`\n]{4,80})(?P=tick)~~"
)

# «systemID password: X» / «логин: X» / «service_account Example1» — пары «слово пробел значение» в блоке «Учетки логин-пароль»
PAIR_LOGIN_PASSWORD = re.compile(
    r"(?im)^(?P<name>[A-Za-z][\w.@-]{2,40})\s+(?P<val>[^\s\n`«»\"'<>:;,()]{4,60})\s*$"
)

# «admin / Example1» — логин/пароль через слэш (логин — слово без пробелов)
SECRET_SLASH2 = re.compile(r"(?m)^(?P<pre>[\s>*\-—•]*(?:admin|root|user|tv|support|test)[\w.@-]{0,40}[ \t\u00a0]*/[ \t\u00a0]*)(?P<val>[^\s/\n]{4,60})$")

# «Panel-auth: admin : Example1» и «Basic: user / Example1» — строка с auth-префиксом
SECRET_AUTH_LINE = re.compile(
    r"(?im)^(?P<pre>[^\n]{0,60}?(?:auth|basic|cms|panel|логин|login)[^\n]{0,40}?[:—–-][ \t\u00a0]*)"
    r"(?P<login>[\w.@-]{2,40})[ \t\u00a0]*[:/][ \t\u00a0]*(?P<val>[^\s/\n]{4,60})\s*$"
)

# «api key - abcd...» — ключ с пробелом и тире
SECRET_SPACED_KEY = re.compile(
    r"(?i)(?P<pre>\b(?:api[ _-]?key|private[ _-]?key|public[ _-]?key|access[ _-]?key|auth[ _-]?key|"
    r"partner[ _-]?key|signer[ _-]?key)\s*[:=—–-]\s*)(?P<val>[^\s`«»\"'<>]{4,120})"
)

# «\_service_token: Example1» — пары «имя_ключа: значение» где имя содержит key/token/secret/пароль-подобное
SECRET_NAMED_PAIR = re.compile(
    r"(?im)^[\\\s>*\-—•]*(?P<name>[\w.-]*(?:key|token|secret|password|passwd|pass|salt|pwd)[\w.-]*)[ \t\u00a0]*[:=][ \t\u00a0]*"
    r"(?P<val>[^\s`«»\"'<>]{4,120})\s*$"
)

# «ключ»: «значение» / 'ключ': 'значение' — JSON и кавычки (в т.ч. «createSubscriptionToken»)
SECRET_QUOTED_KV = re.compile(
    r'(?i)(?P<q>["\'])(?P<name>[A-Za-z0-9_-]*(?:password|passwd|pwd|api[_-]?key|apikey|api-key|secret|token|private[ _-]?key|client[_-]?secret|auth[_-]?key)[A-Za-z0-9_-]*)(?P=q)'
    r'\s*[:=]\s*(?P<vq>["\'])(?P<val>[^"\'\n]{4,})(?P=vq)'
)

# «логин / пароль»: <email> / пароль, account: login / пароль
SECRET_SLASH = re.compile(
    r'(?im)(?P<left>(?:<[^>\s]+@[\w.-]+>|[\w.+-]+@[\w.-]+|[A-Za-z0-9_]+))\s*/\s*(?P<val>[A-Za-z0-9_!@#$%^&*+=.,-]{5,})(?![\w.-])'
)


def redact_tables(text: str) -> tuple[str, int]:
    """Маскирует значения в колонках-«пароль»/«token» GFM-таблиц."""
    lines = text.splitlines()
    count = 0
    i = 0
    while i < len(lines) - 1:
        if lines[i].startswith("|") and re.match(r"^\|[-: |]+\|\s*$", lines[i + 1]):
            head = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            secret_cols = [k for k, c in enumerate(head) if TABLE_SECRET_HEADER.search(c)]
            if secret_cols:
                j = i + 2
                while j < len(lines) and lines[j].startswith("|"):
                    cells = lines[j].split("|")
                    # split('|') даёт ['', cell1, cell2, ..., ''] если строка начинается и кончается '|'
                    changed = False
                    for k in secret_cols:
                        idx = k + 1
                        if idx < len(cells):
                            raw = cells[idx].strip()
                            if raw and raw != "<redacted>" and not raw.startswith("<"):
                                cells[idx] = " <redacted> "
                                changed = True
                                count += 1
                    if changed:
                        lines[j] = "|".join(cells)
                    j += 1
                i = j
                continue
        i += 1
    return "\n".join(lines), count

# Пароли, упомянутые в кавычках/ёлочках рядом со словом «пароль»
SECRET_QUOTED = re.compile(
    r"(?i)(парол\w*|password)\b[^.\n]{0,60}?[«\"']([^«»\"'\n]{4,})[»\"']"
)
# «секрет должен быть с ролью "..."» — это имя роли, а не значение секрета
ROLE_HINT = re.compile(r"(?i)(роль\w*|role|роли|ролью|название|имя|name)\s*[:—-]?\s*[«\"']?\s*$")

REDACTED = "<redacted>"

# значения, которые конвертер реально замаскировал (для повторного свипа по всем страницам)
REDACTED_VALUES: set[str] = set()


def _remember(value: str) -> None:
    v = (value or "").strip().strip("`'\"«»")
    if len(v) >= 6 and not v.startswith(("<", "http", "www.")):
        REDACTED_VALUES.add(v)


def redact_pair_blocks(text: str) -> tuple[str, int]:
    """В блоках «Учетки логин-пароль» строки вида «NAME VALUE» — это логин+пароль."""
    lines = text.splitlines()
    count = 0
    for i, ln in enumerate(lines):
        if not re.search(r"(?i)(логин[- ]?пароль|уч[её]тк|учетк|credentials)", ln):
            continue
        # в следующих 15 строках — пары «слово значение»
        for j in range(i + 1, min(i + 15, len(lines))):
            if not lines[j].strip():
                break
            if re.match(r"^\s*[#|<>`]", lines[j]):
                continue
            m = PAIR_LOGIN_PASSWORD.match(lines[j].rstrip())
            if m and m.group("name") not in ("Примечание", "Пример", "Пароль", "Логин"):
                lines[j] = lines[j][: m.start("val")] + REDACTED + lines[j][m.end("val"):]
                count += 1
    return "\n".join(lines), count


def redact_text(text: str) -> tuple[str, int]:
    """Маскирует секреты в готовом Markdown. Возвращает (текст, число замен)."""
    count = 0

    text, n_tab = redact_tables(text)
    count += n_tab

    text, n_pairs = redact_pair_blocks(text)
    count += n_pairs

    def kv_repl(m: re.Match) -> str:
        nonlocal count
        key, sep, val = m.group("key"), m.group("sep"), m.group("val")
        if val.startswith("<") and val.endswith(">"):
            return m.group(0)
        if val.lower() in ("true", "false", "none", "null", "password", "токен", "пароль"):
            return m.group(0)
        count += 1
        _remember(val)
        return f"{key}{sep}{REDACTED}"

    text = SECRET_KV.sub(kv_repl, text)

    # URL с логином/паролем
    def url_auth_repl(m: re.Match) -> str:
        nonlocal count
        count += 1
        return f"{m.group('pre')}{m.group('user')}:{REDACTED}@"

    text = SECRET_URL_AUTH.sub(url_auth_repl, text)

    # «пароль — `X`»
    def tick_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if not val or val.lower() in ("password", "пароль", "none", "null", "<redacted>"):
            return m.group(0)
        count += 1
        return f"{m.group('pre')}`{REDACTED}`"

    text = SECRET_PASSWORD_TICK.sub(tick_repl, text)
    text = SECRET_PASSWORD_TICK_LONG.sub(tick_repl, text)

    def pwd_word_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if val.lower() in ("по", "умолчанию", "нет", "другой", "меняется", "у", "в", "см", "только", "для"):
            return m.group(0)
        count += 1
        return m.group("pre") + REDACTED

    text = SECRET_PASSWORD_WORD.sub(pwd_word_repl, text)

    def strike_repl(m: re.Match) -> str:
        nonlocal count
        count += 1
        return f"{m.group('key')}{m.group('sep')} {REDACTED}"

    text = SECRET_STRIKE.sub(strike_repl, text)

    def slash2_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if val.lower() in ("true", "false", "none", "да", "нет") or re.search(r"\.(?:md|py|sh|ya?ml|json)$", val):
            return m.group(0)
        count += 1
        return m.group("pre") + REDACTED

    text = SECRET_SLASH2.sub(slash2_repl, text)

    def auth_line_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if val.lower() in ("true", "false", "none", "да", "нет", "admin", "root") or val.startswith(("http", "<")):
            return m.group(0)
        count += 1
        return m.group("pre") + m.group("login") + m.group(0)[m.end("login") - m.start(0):m.start("val") - m.start(0)] + REDACTED

    text = SECRET_AUTH_LINE.sub(auth_line_repl, text)

    def spaced_key_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if val.lower() in ("none", "null", "true", "false") or val.startswith(("<", "${")):
            return m.group(0)
        count += 1
        return m.group("pre") + REDACTED

    text = SECRET_SPACED_KEY.sub(spaced_key_repl, text)

    def named_pair_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if val.lower() in ("none", "null", "true", "false") or val.startswith(("<", "${", "http")):
            return m.group(0)
        count += 1
        return m.group(0)[: m.start("val") - m.start(0)] + REDACTED

    text = SECRET_NAMED_PAIR.sub(named_pair_repl, text)

    # «Имя пользователя — X, пароль — Y»
    def userpass_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if not val or val.lower() in ("пароль", "password", "none", "null", "<redacted>"):
            return m.group(0)
        count += 1
        return m.group(0).replace("`" + val + "`", "`" + REDACTED + "`")

    text = SECRET_USER_PASS.sub(userpass_repl, text)

    # «логин % пароль»: маскируем значение справа от %
    def percent_repl(m: re.Match) -> str:
        nonlocal count
        left, val = m.group("left"), m.group("val")
        if re.match(r"^[\d\s*+\-.,]+$", left.strip()):
            return m.group(0)   # «100 % скидку»
        if "${" in val or "%s" in val or "$(" in val or val.endswith("%"):
            return m.group(0)
        if re.match(r"(?i)^(?:password|пароль|pass|pwd)\b", val):
            return m.group(0)   # «echo "user % password: ..."» — шаблон из скрипта
        if val.startswith(("./", "../", "/", "~")) or re.search(r"\.(?:py|sh|json|ya?ml|conf|log|txt|md)$", val):
            return m.group(0)
        count += 1
        return m.group(0)[: m.start("val") - m.start(0)] + REDACTED

    text = SECRET_PERCENT.sub(percent_repl, text)

    def quoted_repl(m: re.Match) -> str:
        nonlocal count
        word, value = m.group(1), m.group(2)
        if value.lower() in ("redacted",):
            return m.group(0)
        prefix = m.group(0)[:m.start(2) - m.start(0)]
        if ROLE_HINT.search(prefix):
            return m.group(0)
        count += 1
        return m.group(0).replace(f"«{value}»", f"«{REDACTED}»").replace(f"\"{value}\"", f"\"{REDACTED}\"").replace(
            f"'{value}'", f"'{REDACTED}'")

    # «ключ»: «значение» (JSON, кавычки) и пары «логин / пароль»
    def quoted_kv_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val")
        if val.startswith("<") or val.lower() in ("none", "null", "redacted", "true", "false"):
            return m.group(0)
        count += 1
        _remember(val)
        return m.group(0).replace(m.group("vq") + val + m.group("vq"), m.group("vq") + REDACTED + m.group("vq"))

    text = SECRET_QUOTED_KV.sub(quoted_kv_repl, text)

    def slash_repl(m: re.Match) -> str:
        nonlocal count
        left, val = m.group("left"), m.group("val")
        # только явный контекст: e-mail в угловых скобках или слово login/account/логин перед парой
        before = m.string[max(0, m.start() - 40):m.start()]
        email_ctx = left.startswith("<") and "@" in left
        word_ctx = bool(re.search(r"(?i)(account|логин|login|user|пользовател|аккаунт)\s*[:=—-]?\s*$", before))
        if not (email_ctx or word_ctx):
            return m.group(0)
        if re.match(r"(?i)(and|or|или|и|http|https|www|ru|com|net|org|dev|да|нет)$", val):
            return m.group(0)
        if "/" in val or val.startswith((".", "-")):
            return m.group(0)
        count += 1
        return m.group(0)[: m.start("val") - m.start(0)] + REDACTED

    text = SECRET_SLASH.sub(slash_repl, text)

    # markdown-выделенные ключи: **token** = …, `apiKey` = …
    def bold_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val")
        if val.startswith("<") or val.lower() in ("none", "null", "***", "redacted"):
            return m.group(0)
        count += 1
        _remember(val)
        return f"{m.group('key')}{m.group('name')}{m.group('key')}{m.group('sep')}{REDACTED}"

    text = SECRET_MD_BOLD.sub(bold_repl, text)

    def plain_repl(m: re.Match) -> str:
        nonlocal count
        count += 1
        return m.group("key") + REDACTED

    text = SECRET_PLAIN.sub(plain_repl, text)
    text = SECRET_PASS_SPACE.sub(plain_repl, text)

    text = SECRET_QUOTED.sub(quoted_repl, text)

    def nextline_repl(m: re.Match) -> str:
        nonlocal count
        val = m.group("val").strip()
        if not val or val.startswith(("<", "«", "#", "-", "*", "[", "http://", "https://")):
            return m.group(0)
        if "](" in val or "www." in val:
            return m.group(0)
        count += 1
        return m.group("head") + REDACTED

    text = SECRET_NEXTLINE.sub(nextline_repl, text)

    # PEM-ключи
    pem = re.compile(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?-----END \1-----", re.S)
    n = len(pem.findall(text))
    if n:
        text = pem.sub(lambda m: f"-----BEGIN {m.group(1)}-----\n{REDACTED}\n-----END {m.group(1)}-----", text)
        count += n

    return text, count


# ----------------------------------------------------------------------------
# Преобразование HTML одной страницы
# ----------------------------------------------------------------------------

class Converter:
    def __init__(self, project: str, manifest: dict, pages: dict[str, dict], out_dir: Path,
                 redact: bool = True) -> None:
        self.redact = redact
        # pages: title -> {"slug", "parent", ...}
        self.project = project
        self.manifest = manifest
        self.pages = pages
        self.out_dir = out_dir
        self.proj_dir = RAW / project
        self.md_dir = out_dir / project / "pages"

        # индексы для перелинковки
        self.by_title = {t: p["slug"] for t, p in pages.items()}
        self.by_title_norm = {re.sub(r"[\s_]+", " ", t).strip().lower(): p["slug"] for t, p in pages.items()}
        self.att_index: dict[int, dict] = {}
        for p in manifest["pages"]:
            for a in p.get("attachments", []):
                self.att_index[a["id"]] = a
        for a in manifest.get("external_attachments", []):
            self.att_index[a["id"]] = a
        self.att_by_name: dict[str, dict] = {}
        for a in self.att_index.values():
            self.att_by_name.setdefault((a["filename"] or "").lower(), a)
        self.host = ""
        self.base_url = ""

    # ---- ссылки ----

    def page_slug(self, project: str, title: str) -> str | None:
        title = unquote_url(title).strip()
        if project == self.project:
            slug = self.by_title.get(title)
            if slug:
                return slug
            return self.by_title_norm.get(re.sub(r"[\s_]+", " ", title).strip().lower())
        return None

    def resolve_href(self, href: str | None) -> str | None:
        """Возвращает локальный относительный путь или исходный URL."""
        if not href:
            return None
        href = href.strip()
        if href.startswith("#"):
            return href
        if href.startswith(("mailto:", "data:")):
            return href

        try:
            parsed = urllib.parse.urlsplit(href)
        except ValueError:
            # неэкранированные квадратные скобки (http://[subdomain].host) ломают парсер
            parsed = urllib.parse.urlsplit(href.replace("[", "%5B").replace("]", "%5D"))
        path, query = parsed.path, parsed.query
        # абсолютные ссылки на собственный хост сведём к пути
        if parsed.scheme in ("http", "https") and parsed.netloc and self.host and parsed.netloc == self.host:
            href = path + (("?" + query) if query else "")

        # ссылки на вики-страницы своего или чужих проектов
        m = re.match(r"^/projects/([^/]+)/wiki(?:/(.*))?$", path)
        if m:
            proj, raw_title = m.group(1), m.group(2) or ""
            if raw_title in ("", "index", "date_index", "new"):
                return None  # служебные
            title = unquote_url(raw_title)
            if proj == self.project:
                slug = self.page_slug(proj, title)
                if slug:
                    return f"{slug}.md"
                return None  # страница не существует
            slug = self.cross_slug.get((proj, title.lower())) if hasattr(self, "cross_slug") else None
            if slug:
                return f"../../{proj}/pages/{slug}.md"
            # проект ещё не выгружен — оставляем рабочую ссылку на Redmine
            return self.base_url + path

        # вложения
        if path.startswith("/attachments/"):
            aid = None
            mm = re.match(r"^/attachments/(?:download/|thumbnail/)?(\d+)", path)
            if mm:
                aid = int(mm.group(1))
            if aid and aid in self.att_index:
                return f"../files/{encode_file_href(Path(self.att_index[aid]['path']).name)}"
            return None

        # ссылки на тикеты/пользователей и прочую навигацию Redmine — на абсолютный URL Redmine
        if path.startswith(("/issues", "/users/", "/projects/", "/versions/", "/time_entries/", "/my/",
                            "/issues/")):
            if self.base_url:
                return self.base_url + path + (("?" + query) if query else "")
            return None
        # «/<хост>/users/...» — относительный путь от корня, который имел в виду автор
        if self.host and path.startswith("/" + self.host + "/"):
            if self.base_url:
                return self.base_url + path[len("/" + self.host):] + (("?" + query) if query else "")

        # относительные картинки (например, !img.png! → src="img.png")
        if not parsed.scheme and path and not path.startswith("/"):
            name = Path(unquote_url(path)).name
            att = self.att_by_name.get(name.lower())
            if att:
                return f"../files/{encode_file_href(Path(att['path']).name)}"
            return href

        return href

    def rewrite_links(self, wiki: Tag) -> None:
        """Переписывает href/src внутри wiki-контейнера на локальные пути."""
        for a in list(wiki.select("a[href]")):
            href = a.get("href") or ""
            if "wiki-anchor" in (a.get("class") or []):
                continue
            if a.select_one("img") is not None and "thumbnail" in (a.get("class") or []):
                continue  # обработается в _convert_images
            new = self.resolve_href(href)
            if new is None:
                # ссылка ведёт на отсутствующую/служебную страницу: оставляем текст
                a.unwrap()
            else:
                a["href"] = new
                # pandoc не превращает <a> в Markdown, если есть class/id/style
                for attr in ("class", "id", "style", "rel", "data-remote", "data-method", "target"):
                    if attr in a.attrs:
                        del a[attr]

        for img in list(wiki.select("img[src]")):
            src = img.get("src") or ""
            if src.startswith("data:"):
                continue
            new = self.resolve_href(src)
            if new is None:
                img.decompose()
            else:
                img["src"] = new
                for attr in ("class", "id", "style", "width", "height", "data-"):
                    if attr in img.attrs:
                        del img[attr]

        # style у <p> (выравнивание) и <span> (цвета/фон) — в Markdown их не перенести,
        # без очистки pandoc оставляет сырой HTML; цвет сохраняем как есть текстом.
        for p in list(wiki.select("p[style]")):
            del p["style"]
        for sp in list(wiki.select("span[style]")):
            # сохраняем только текстовое содержимое
            for attr in ("class", "id", "style"):
                if attr in sp.attrs:
                    del sp[attr]
        # заголовки/ячейки с id/style → чистим, чтобы pandoc обработал как Markdown
        for el in list(wiki.select("h1[id], h2[id], h3[id], h4[id], h5[id], td[style], th[style], h2[style], h3[style]")):
            for attr in ("id", "style"):
                if attr in el.attrs:
                    del el[attr]
        # таблицы: class/style/id на table/tr/td/th заставляют pandoc оставлять сырой HTML
        for el in list(wiki.select("table, thead, tbody, tr, td, th")):
            for attr in ("class", "style", "id", "width", "border", "cellpadding", "cellspacing", "align"):
                if attr in el.attrs:
                    del el[attr]
        # ul/ol/li с class/id — тоже (например, вложенные списки CodeRay)
        for el in list(wiki.select("ul[class], ol[class], li[class]")):
            for attr in ("class", "id", "style"):
                if attr in el.attrs:
                    del el[attr]
        # code/abbr: class у code в <pre> — нужен для определения языка; вне pre — убираем
        for el in list(wiki.select("code[class], code[style]")):
            if el.find_parent("pre") is None:
                for attr in ("class", "style"):
                    if attr in el.attrs:
                        del el[attr]
        for el in list(wiki.select("ins, del")):
            for attr in ("class", "style", "cite", "datetime"):
                if attr in el.attrs:
                    del el[attr]
        for el in list(wiki.select("blockquote[class], blockquote[style]")):
            for attr in ("class", "style"):
                if attr in el.attrs:
                    del el[attr]
        # <br/> внутри ячеек таблиц заставляет pandoc отдавать таблицу сырым HTML
        for br in list(wiki.select("td br, th br")):
            br.replace_with(" ")
        # <p> внутри ячеек — тоже проблема для pandoc
        for cell in list(wiki.select("td p, th p")):
            cell.unwrap()
        # <pre> внутри ячейки таблицы → <code> (иначе таблица остаётся сырым HTML)
        for pre in list(wiki.select("td pre, th pre")):
            code = self.soup.new_tag("code")
            code.string = pre.get_text().strip().replace("\n", "; ")
            pre.replace_with(code)
        # <ul>/<ol> в ячейках → плоский текст «; ; »
        for lst in list(wiki.select("td ul, td ol, th ul, th ol")):
            items = [li.get_text(" ", strip=True) for li in lst.select("li")]
            lst.replace_with("; ".join(items))

    # ---- чистка служебного ----

    def strip_chrome(self, wiki: Tag) -> None:
        for sel in ("div.contextual", "a.wiki-anchor", "ul.toc", "script"):
            for el in wiki.select(sel):
                el.decompose()
        for el in wiki.find_all("a", attrs={"name": True}):
            el.decompose()
        # пустые span'ы-якоря: <span id="..."></span>
        for sp in wiki.find_all("span", attrs={"id": True}):
            if not sp.get_text(strip=True) and not sp.find(True):
                sp.decompose()

    # ---- оставшиеся макросы ({{toc}}, {{collapse...}} и т.п.) вне <pre> ----

    def drop_leftover_macros(self, wiki: Tag) -> None:
        rx = re.compile(r"\{\{\s*(toc|collapse|thumbnail|drawio|drawio_attach)\b[^}]*\}\}")
        for el in list(wiki.find_all(string=True)):
            if el.find_parent(["pre", "code", "script", "style"]) is not None:
                continue
            txt = str(el)
            if "{{" not in txt:
                continue
            new = rx.sub("", txt)
            if new != txt:
                el.replace_with(new)

    # ---- collapse → details ----

    def convert_collapse(self, wiki: Tag) -> int:
        n = 0
        for div in list(wiki.select("div.collapsed-text")):
            cid = div.get("id")
            title = "Показать"
            if cid:
                anchor = wiki.select_one(f'a.collapsible[id="{cid}-show"]')
                if anchor is None:
                    for a in wiki.select("a.collapsible"):
                        if cid in (a.get("onclick") or ""):
                            anchor = a
                            break
                if anchor is not None and anchor.get_text(strip=True) not in ("", "Показать"):
                    title = anchor.get_text(" ", strip=True)
                for a in list(wiki.select(f'a.collapsible[id="{cid}-show"], a.collapsible[id="{cid}-hide"]')):
                    a.decompose()
            # внутри ячейки таблицы <div>/<details> ломает pandoc — разворачиваем содержимое
            if div.find_parent(["td", "th"]) is not None:
                for child in list(div.children):
                    div.insert_before(child)
                div.decompose()
                n += 1
                continue
            # div → details-block
            div.name = "div"
            div.attrs = {"class": "details", "data-summary": title}
            n += 1
        # оставшиеся анкоры collapse без текста (если div не нашли)
        for a in list(wiki.select("a.collapsible")):
            a.decompose()
        return n

    # ---- изображения ----

    def convert_images(self, wiki: Tag) -> int:
        n = 0
        # {{thumbnail(...)}} → <a class="thumbnail" href="/attachments/ID"><img src="/attachments/thumbnail/ID/400"></a>
        for a in list(wiki.select("a.thumbnail")):
            aid = None
            img = a.select_one("img")
            mm = re.match(r"^/attachments/(\d+)", a.get("href") or "")
            if mm:
                aid = int(mm.group(1))
            if aid is None or aid not in self.att_index:
                continue
            att = self.att_index[aid]
            new_img = self.soup.new_tag("img")
            new_img["src"] = f"../files/{encode_file_href(Path(att['path']).name)}"
            new_img["alt"] = a.get("title") or att.get("filename") or ""
            a.replace_with(new_img)
            n += 1

        # {{drawio(...)}} → <div class="mxgraph" data-mxgraph='{"xml": "...", ...}'> → ссылка на .xml вложение
        for div in list(wiki.select("div.mxgraph")):
            data = None
            try:
                raw = div.get("data-mxgraph")
                data = json.loads(raw) if raw else None
            except Exception:
                data = None
            xml = (data or {}).get("xml") or ""
            # диаграмма приходит inline-ом; подбираем вложение по имени (если есть .xml)
            att = None
            for cand in self._page_attachments(wiki):
                if cand["filename"].lower().endswith((".xml", ".drawio", ".svg")) and len(xml) > 0:
                    att = cand
                    break
            p = self.soup.new_tag("p")
            if att is not None:
                link = self.soup.new_tag("a", href=f"../files/{encode_file_href(Path(att['path']).name)}")
                link.string = f"Диаграмма drawio: {att['filename']}"
                p.append(link)
            else:
                em = self.soup.new_tag("em")
                em.string = "[диаграмма drawio — исходник недоступен]"
                p.append(em)
            div.replace_with(p)
            n += 1

        # {{drawio_attach(...)}} → <img class="drawioDiagram" src="data:image/png;base64,...">
        for img in list(wiki.select("img.drawioDiagram")):
            alt = img.get("alt") or ""
            name = re.sub(r"^Diagram\s+", "", alt).strip()
            att = self.att_by_name.get(name.lower())
            if att is None:
                # ищем похожие по имени среди вложений страницы
                for cand in self._page_attachments(wiki):
                    if name and cand["filename"].lower().startswith(name.lower()):
                        att = cand
                        break
            em = self.soup.new_tag("em")
            if att is not None:
                new_img = self.soup.new_tag("img")
                new_img["src"] = f"../files/{encode_file_href(Path(att['path']).name)}"
                new_img["alt"] = name or att["filename"]
                img.replace_with(new_img)
            else:
                em.string = f"[диаграмма drawio: {name or 'без имени'}]"
                img.replace_with(em)
            n += 1
        return n

    def _page_attachments(self, wiki: Tag) -> list[dict]:
        # в self.current_page_attachments подставляется перед вызовом
        return getattr(self, "current_page_attachments", [])

    # ---- главный проход ----

    def convert_page(self, page: dict, title_by_slug: dict[str, str]) -> dict:
        slug = page["slug"]
        title = page["title"]
        html_path = self.proj_dir / "html" / f"{slug}.html"
        stats = {"title": title, "slug": slug, "collapses": 0, "images": 0, "warnings": []}
        if not html_path.exists():
            stats["warnings"].append("нет HTML")
            return stats

        soup = BeautifulSoup(html_path.read_text(encoding="utf-8", errors="replace"), "lxml")
        self.soup = soup
        wiki = soup.select_one("div.wiki.wiki-page")
        if wiki is None:
            stats["warnings"].append("нет div.wiki.wiki-page")
            return stats

        self.current_page_attachments = page.get("attachments", [])
        self.strip_chrome(wiki)
        self.drop_leftover_macros(wiki)
        stats["collapses"] = self.convert_collapse(wiki)
        stats["images"] = self.convert_images(wiki)
        self.rewrite_links(wiki)

        # подзаголовок-заголовок страницы: если в вики нет h1, добавим из title
        if wiki.find(["h1", "h2", "h3"]) is None and title:
            h = soup.new_tag("h1")
            h.string = title
            wiki.insert(0, h)

        md = self.pandoc(str(wiki))
        md = self.postprocess(md, title)
        if self.redact:
            md, n_red = redact_text(md)
        else:
            n_red = 0
        stats["redacted"] = n_red

        # вложения, прикреплённые к странице, но не упомянутые в тексте
        att_list = page.get("attachments", [])
        if att_list:
            mentioned = {Path(u).name for u in re.findall(r"\]\(([^)\s]+)", md)}
            missing = [a for a in att_list if Path(a["path"]).name not in mentioned and (a.get("filename") or "")]
            if missing:
                lines = ["", "## Вложения", ""]
                for a in missing:
                    name = Path(a["path"]).name
                    label = (a.get("filename") or name).replace("[", "\\[").replace("]", "\\]")
                    href = encode_file_href(name)
                    lines.append(f"- [{label}](../files/{href})")
                md = md.rstrip() + "\n" + "\n".join(lines) + "\n"
                stats["attachments_appended"] = len(missing)

        out_file = self.md_dir / f"{slug}.md"
        out_file.write_text(md, encoding="utf-8")
        stats["chars"] = len(md)
        stats["md"] = str(out_file.relative_to(self.out_dir))
        return stats

    def pandoc(self, html: str) -> str:
        cmd = [PANDOC, "-f", "html", "-t", "gfm", "--wrap=none"]
        if LUA_FILTER.exists():
            cmd += [f"--lua-filter={LUA_FILTER}"]
        r = subprocess.run(cmd, input=html, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"pandoc: {r.stderr[:300]}")
        return r.stdout

    def postprocess(self, md: str, title: str) -> str:
        # 1) убрать внешнюю обёртку <div class="wiki wiki-page"> ... </div>, которую pandoc оставил
        md = md.strip()
        md = re.sub(r'^<div class="wiki wiki-page">\s*', "", md)
        md = re.sub(r"\s*</div>\s*$", "", md)

        # 2) пустые ссылки [](…), появившиеся из картинок-без-файла и т.п. (но не трогаем ![](...))
        md = re.sub(r"(?<!!)\[\]\([^)\s]*\)", "", md)

        # 3) пробелы перед переводами строк: убрать хвостовые «  » в таблицах/абзацах не трогаем
        md = re.sub(r"[ \t]+\n", lambda m: m.group(0) if m.group(0).endswith("  \n") else "\n", md)

        # 4) случайные «¶» от якорей Redmine в заголовках и footnote-ссылки ↩︎
        md = md.replace("¶ ", " ").replace("¶", "")
        md = re.sub(r"<a [^>]*>↩[^<]*</a>", "", md)

        # 5) заголовок страницы: H1 из названия — только если в тексте вообще нет H1
        header = "" if re.search(r"^# ", md, re.M) else f"# {title}\n\n"
        return (header + md).strip() + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", required=True)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--no-redact", action="store_true", help="не вычищать секреты")
    ap.add_argument("--out-dir-only", action="store_true",
                    help="не копировать вложения (быстрая сборка только страниц, напр. для реестра секретов)")
    args = ap.parse_args()

    proj_dir = RAW / args.project
    manifest_path = proj_dir / "manifest.json"
    if not manifest_path.exists():
        raise SystemExit(
            f"Нет {manifest_path}. Сначала выгрузите проект:\n"
            f"    python3 tools/fetch_wiki.py --project {args.project}"
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out_dir = Path(args.out)
    (out_dir / args.project / "pages").mkdir(parents=True, exist_ok=True)
    if not args.out_dir_only:
        (out_dir / args.project / "files").mkdir(parents=True, exist_ok=True)
        # копируем вложения рядом с Markdown (ссылки вида ../files/<id>__<имя>)
        copied = 0
        for src in (proj_dir / "files").glob("*"):
            if src.is_file():
                dst = out_dir / args.project / "files" / src.name
                if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                    shutil.copy2(src, dst)
                copied += 1
        print(f"Файлов вложений в выводе: {copied}")

    pages_by_title = {p["title"]: p for p in manifest["pages"]}
    conv = Converter(args.project, manifest, pages_by_title, out_dir, redact=not args.no_redact)
    import os as _os
    _url = _os.environ.get("REDMINE_URL", "")
    if not _url:
        from redmine_api import load_redmine_env
        load_redmine_env()
        _url = _os.environ.get("REDMINE_URL", "")
    conv.host = urllib.parse.urlsplit(_url).netloc if _url else ""
    conv.base_url = _url.rstrip("/") if _url else ""

    # кросс-проектные индексы (если рядом уже выгружены другие проекты)
    conv.cross_slug = {}
    for other in sorted(RAW.glob("*/manifest.json")):
        if other.parent.name == args.project:
            continue
        try:
            om = json.loads(other.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for p in om.get("pages", []):
            conv.cross_slug[(other.parent.name, p["title"].lower())] = p["slug"]

    t0 = time.time()
    results = []
    for i, page in enumerate(manifest["pages"], 1):
        try:
            st = conv.convert_page(page, {})
        except Exception as exc:  # noqa: BLE001
            st = {"title": page["title"], "slug": page["slug"], "warnings": [f"ошибка: {exc}"]}
        results.append(st)
        if i % 25 == 0 or i == len(manifest["pages"]):
            print(f"  [{i}/{len(manifest['pages'])}]", flush=True)
    if args.no_redact:
        pass  # маскирование отключено через Converter(redact=False)
    report = {
        "project": args.project,
        "converted_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pages": len(results),
        "warnings": [r for r in results if r.get("warnings")],
        "redacted_total": sum(r.get("redacted", 0) for r in results),
        "chars": sum(r.get("chars", 0) for r in results),
    }
    (out_dir / "convert_report.json").write_text(json.dumps({"projects": [report], "pages": results},
                                                            ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Готово за {time.time() - t0:.0f} c: страниц {len(results)}, "
          f"маскирований {report['redacted_total']}, предупреждений {len(report['warnings'])}")
    for w in report["warnings"][:10]:
        print("  ", w)


if __name__ == "__main__":
    main()
