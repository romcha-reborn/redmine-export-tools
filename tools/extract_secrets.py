#!/usr/bin/env python3
"""Реестр учётных данных и секретов, найденных в вики (для контроля доступа/аудита).

Читает невычищенные версии страниц (raw/_no_redact/<project>/pages/*.md),
применяет те же шаблоны, что и маскирование в convert_wiki.py, и складывает
найденное в структурированный вид:

  seclib/secrets.jsonl — одна запись на находку:
      value, type, login, key, context, project, title, page, url, section, line
  seclib/secrets.csv   — то же для таблиц/Excel (UTF-8 с BOM)
  seclib/summary.json  — сводка: по типам, по проектам, повторное использование

Чтобы получить невычищенные страницы:
    for p in $(ls raw/wiki | grep -v index.json); do
      python3 tools/convert_wiki.py --project "$p" --no-redact --out-dir-only --out raw/_no_redact
    done
    python3 tools/extract_secrets.py
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import convert_wiki as cw  # noqa: E402  (переиспользуем шаблоны и фильтры)

NO_REDACT = ROOT / "raw" / "_no_redact"
OUT = ROOT / "seclib"
import os
BASE_URL = os.environ.get("REDMINE_URL", "").strip().rstrip("/") or "https://redmine.example.com"

# Значения-заглушки, которые не считаем секретом
PLACEHOLDER = re.compile(
    r"(?i)^(<|\{\{|%\{|\$|\*+|-{2,}|—+|\.{2,}|x{3,}|redacted|none|null|true|false|да|нет|да/нет|"
    r"password|пароль|pass|secret|секрет|token|токен|ключ|key|логин|login|user|username|админ|admin[\d]*|root|"
    r"changeme|change_me|example|sample|test|todo)$"
)


def load_manifest(project: str) -> dict:
    p = ROOT / "raw" / "wiki" / project / "manifest.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


LOGIN_HINT = re.compile(
    r"(?i)(?:логин|login|user(?:name)?|пользовател[ья]|уч[её]тка|аккаунт|account|basic\s*auth|бейсик)"
    r"\s*[:=—-]?\s*`?([\w.@-]{2,80})`?"
)
URL_RX = re.compile(r"https?://[^\s<>)\]`'\"]+")


def nearby_login(lines: list[str], lineno: int) -> str:
    """Ищет логин рядом со строкой (в ней самой и в 3 строках выше)."""
    for k in range(lineno, max(-1, lineno - 4), -1):
        if k < 0 or k >= len(lines):
            continue
        m = LOGIN_HINT.search(lines[k])
        if m:
            cand = clean_login(m.group(1))
            if cand and cand.lower() not in ("пароль", "password", "панель"):
                return cand
    return ""


def nearby_url(lines: list[str], lineno: int) -> str:
    """Ближайший URL: в строке или выше (для атрибуции «сервис/хост»)."""
    for k in range(lineno, max(-1, lineno - 40), -1):
        if k < 0 or k >= len(lines):
            continue
        m = URL_RX.search(lines[k])
        if m:
            return m.group(0).rstrip(".,;:")
    return ""


def section_of(lines: list[str], lineno: int) -> str:
    """Ближайший заголовок над строкой."""
    for i in range(lineno, -1, -1):
        m = re.match(r"^(#{1,6})\s+(.+)$", lines[i])
        if m:
            return m.group(2).strip()[:200]
    return ""


def is_placeholder(val: str) -> bool:
    v = (val or "").strip().strip("`'\"«»")
    if not v or len(v) < 3:
        return True
    if PLACEHOLDER.match(v):
        return True
    if v.startswith(("<", "{", "%", "$", "http://", "https://")):
        return True
    return False


def norm_value(v: str) -> str:
    v = (v or "").strip().strip("`'\"«»")
    v = v.rstrip("`").strip()
    v = v.rstrip("),.;:").strip()
    return v


LOGIN_JUNK = re.compile(
    r"(?i)(http[s]?://\S+|\b(?:бейсик|basic\s*auth|basic|логин|login|пароль|password|учетка|учётка|учетки|панель|cms|rc|prod)\b[^:]*?:?)"
)
SHELL_PROMPT = re.compile(r"^[\w.@-]+@[\w.-]+(?:\s+\S+)?\s*$")
PATHISH = re.compile(r"^(?:\.{0,2}/|~/|/|[A-Za-z]:\\)")


def clean_login(raw: str) -> str:
    """Извлекает из левой части «логин»: убирает префиксы «CMS: …», URL, служебные слова."""
    s = (raw or "").strip().strip("`'\"«»")
    if not s:
        return ""
    # последний фрагмент после двоеточия/дефиса/«%»
    parts = re.split(r"\s+[—-]\s+|\s*:\s+|\s*был\s+|\s+для\s+", s)
    for cand in reversed(parts):
        cand = cand.strip()
        if not cand:
            continue
        if SHELL_PROMPT.match(cand):
            continue
        # «бейсик как на CMS (admin» → admin; «- CMS портал (tv» → tv
        cand = re.sub(r"<<?[^>]*>>?", "", cand).strip()
        m = re.search(r"\(([\w.@-]{2,40})\)?$", cand)
        if m and cand.count("(") >= 1:
            cand = m.group(1)
        cand = re.sub(r"(?i)^(?:бейсик|basic|basic\s*auth|логин|login|пароль|password|учетка|учётка|учетка\s+для\s+проверки\s+\w{1,3}|учетка\s+для\s+review)\s*[:=-]?\s*", "", cand)
        cand = re.sub(r"(?i)^(?:как\s+на|как\s+в)\s+\S+\s+", "", cand).strip()
        if cand and len(cand) <= 60 and "@" not in cand and cand not in ("admin",):
            return cand.strip("`'\"«» ")
        if cand == "admin":
            return cand
    return ""


def looks_like_command(v: str) -> bool:
    v = (v or "").strip()
    if PATHISH.match(v):
        return True
    if v.startswith(("./", "../")):
        return True
    if re.search(r"\.(?:py|sh|json|ya?ml|conf|cfg|log|txt|md)$", v):
        return True
    return False


WORDY = re.compile(r"(?i)^(?:[а-яёa-z0-9]+[ ,.;:!?()\[\]=-]*){2,}$")


def looks_like_phrase(v: str) -> bool:
    """«хеш который выдала команда», «обычная фраза из текста» — это не значение секрета."""
    v = (v or "").strip()
    if len(v) > 160:
        return False
    if re.match(r"^\w+\s*:\s*\S+$", v):  # «length: 6», «login: user» — это пары, не значение
        return True
    if " " in v and WORDY.match(v):
        return True
    if v.endswith("?") or v.endswith("."):
        return True
    if v.startswith("#") or v.startswith("//"):
        return True
    if re.match(r"^[\w.-]+@[\w.-]+:\S*%?\s", v):  # shell-промпт «root@switch:RE:0% ls»
        return True
    if "${" in v or "{{" in v or "%{" in v:      # шаблонная подстановка из скрипта
        return True
    if re.fullmatch(r"[\d.]+", v):               # голый IP/число (не пароль-секрет)
        return True
    if v.startswith("##") or v.startswith("--"):   # заголовок/флаг
        return True
    if re.fullmatch(r"[а-яё]+", v, re.I):          # одно русское слово: «таблице» — не секрет
        return True
    if v.lower() in ("rules", "table", "admin", "root", "user", "username", "login", "password", "pass", "secret", "token", "key"):
        return True
    return False


def looks_like_link(v: str) -> bool:
    """«[к Cisco UCM](...)» — ссылка в ячейке, а не пароль."""
    v = (v or "").strip()
    if re.match(r"^\[[^\]]+\]\([^)]+\)$", v):
        return True
    if re.match(r"^https?://\S+$", v) and " " not in v:
        return True
    if re.match(r"^<https?://\S+>$", v):
        return True
    return False


def harvest_file(path: Path, project: str, title_map: dict[str, str]) -> list[dict]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    slug = path.stem
    title = title_map.get(slug, slug)
    page_url = f"{BASE_URL}/projects/{project}/wiki/{urllib.parse.quote(title, safe='')}"
    found: list[dict] = []

    def add(value: str, kind: str, lineno: int, raw_line: str, login: str = "", key: str = "") -> None:
        val = norm_value(value)
        if is_placeholder(val) or looks_like_command(val) or looks_like_link(val) or looks_like_phrase(val):
            return
        if re.search(r"(?i)password|passwd|транскодинг", val) and "-" in val:
            return
        k_norm = re.sub(r"[^a-z0-9]", "", (key or "").lower())
        v_norm = re.sub(r"[^a-z0-9]", "", val.lower())
        if k_norm and v_norm and (v_norm == k_norm or v_norm.endswith(k_norm) or k_norm.endswith(v_norm)):
            return  # значение = само имя ключа/переменной, а не секрет
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", val) and not re.search(r"\d", val) and re.search(r"[a-z][A-Z]", val[1:] or ""):
            # camelCase-идентификатор без цифр: systemID, clientToken, secretKey
            return
        if login and (SHELL_PROMPT.match(login.strip()) or looks_like_link(login)):
            login = ""
        ctx = raw_line.strip()[:300]
        key = re.sub(r"[\r\n]+", " ", (key or "")).strip().strip("-–—: ").strip()[:80]
        lg = (login or "").strip()[:120]
        if not lg:
            lg = nearby_login(lines, lineno)
        found.append({
            "value": val,
            "type": kind,
            "login": lg,
            "key": key.strip()[:80],
            "context": ctx,
            "project": project,
            "title": title,
            "slug": slug,
            "url": page_url,
            "service": nearby_url(lines, lineno),
            "section": section_of(lines, lineno),
            "line": lineno + 1,
        })

    # ---------- 1. Таблицы с колонкой пароль/токен/секрет ----------
    i = 0
    while i < len(lines) - 1:
        if lines[i].startswith("|") and re.match(r"^\|[-: |]+\|\s*$", lines[i + 1]):
            header = [c.strip() for c in lines[i].strip().strip("|").split("|")]
            secret_cols = [k for k, c in enumerate(header) if re.search(r"(?i)парол|password|passwd|secret|токен|token|api[_-]?key", c)]
            login_cols = [k for k, c in enumerate(header) if re.search(r"(?i)логин|login|user|пользовател|account|аккаунт", c)]
            other_cols = [k for k in range(len(header)) if k not in secret_cols]
            if secret_cols:
                j = i + 2
                while j < len(lines) and lines[j].startswith("|"):
                    if re.match(r"^[|\s:-]+$", lines[j]):
                        j += 1
                        continue
                    cells = lines[j].split("|")
                    cells = [c.strip() for c in cells[1:-1]] if len(cells) >= 2 else cells
                    vals = []
                    for k in secret_cols:
                        if k < len(cells) and not is_placeholder(cells[k]):
                            vals.append(cells[k])
                    if vals:
                        login = ""
                        for k in login_cols:
                            cval = cells[k] if k < len(cells) else ""
                            if cval and not is_placeholder(cval) and not looks_like_link(cval):
                                login = cval
                                break
                        # описание строки: первая непустая ячейка из «прочих»
                        desc = " | ".join(cells[k] for k in other_cols if k < len(cells) and cells[k])[:160]
                        for k, v in zip(secret_cols, vals):
                            hname = header[k] if k < len(header) else "?"
                            add(v, "table:" + hname.lower()[:30], j, lines[j], login=login or desc, key=hname)
                    j += 1
                i = j
                continue
        i += 1

    # ---------- 2. пары «логин % пароль» ----------
    for m in re.finditer(r"(?m)^([^\n%]{1,120}?)\s%\s([^\s%]{4,})[^\n]*$", text):
        line_no = text[: m.start()].count("\n")
        left = m.group(1).strip(" `\"'")
        val = m.group(2).strip()
        # отбрасываем строки-шаблоны скриптов (${...}, %s)
        if "${" in val or "%s" in val or "$(" in val or val.endswith("%"):
            continue
        if re.match(r"(?i)^(?:password|пароль|pass|pwd)\b", val) and ":" in left:
            continue  # «echo "user % password: ..."» — шаблон из скрипта
        if val.endswith("`") or val.startswith("`"):
            continue
        if re.match(r"^[\d\s*+\-.,]+$", left.strip()):
            continue  # «100 % скидку» — не логин
        if "$" in left or "`" in left and "`" in val:
            continue
        add(val, "login%password", line_no, lines[line_no] if line_no < len(lines) else m.group(0),
            login=clean_login(left), key="%")

    # ---------- 3. «pass X», «пароль X» ----------
    for rx, kind in ((cw.SECRET_PASS_SPACE, "pass"), (cw.SECRET_PLAIN, "password")):
        for m in rx.finditer(text):
            line_no = text[: m.start()].count("\n")
            val = m.group("val")
            add(val, kind, line_no, lines[line_no] if line_no < len(lines) else m.group(0), key=m.group("key").strip())

    # ---------- 4. пары ключ=значение / ключ: значение ----------
    for m in cw.SECRET_KV.finditer(text):
        val = m.group("val")
        line_no = text[: m.start()].count("\n")
        add(val, "kv", line_no, lines[line_no] if line_no < len(lines) else m.group(0), key=m.group("key"))

    # ---------- 5. ключ в кавычках: "token": "..." ----------
    for m in cw.SECRET_QUOTED_KV.finditer(text):
        line_no = text[: m.start()].count("\n")
        add(m.group("val"), "json", line_no, lines[line_no] if line_no < len(lines) else m.group(0), key=m.group("name"))

    # ---------- 6. markdown-выделенные ключи: **token** = … ----------
    for m in cw.SECRET_MD_BOLD.finditer(text):
        line_no = text[: m.start()].count("\n")
        add(m.group("val"), "bold-kv", line_no, lines[line_no] if line_no < len(lines) else m.group(0), key=m.group("name"))

    # ---------- 7. «пароль» в кавычках/ёлочках ----------
    for m in cw.SECRET_QUOTED.finditer(text):
        line_no = text[: m.start()].count("\n")
        prefix = m.group(0)[: m.start(2) - m.start(0)]
        if cw.ROLE_HINT.search(prefix):
            continue
        add(m.group(2), "quoted-password", line_no, lines[line_no] if line_no < len(lines) else m.group(0), key=m.group(1))

    # ---------- 8. «Пароль:» и значение на следующей строке ----------
    for m in cw.SECRET_NEXTLINE.finditer(text):
        val = m.group("val").strip()
        if val.startswith(("<", "«", "#", "-", "*", "[", "http://", "https://")) or "](" in val:
            continue
        if re.match(r"(?i)^(?:login|логин|user|username|password|пароль|email|e-mail|address|host|port)\s*:", val):
            continue  # это следующая пара «ключ: значение», а не пароль
        line_no = text[: m.start("val")].count("\n")
        add(val, "nextline-password", line_no, lines[line_no] if line_no < len(lines) else val, key=m.group("head").strip())

    # ---------- 9. «логин / пароль» с явным контекстом ----------
    for m in cw.SECRET_SLASH.finditer(text):
        left, val = m.group("left"), m.group("val")
        before = text[max(0, m.start() - 40): m.start()]
        email_ctx = left.startswith("<") and "@" in left
        word_ctx = bool(re.search(r"(?i)(account|логин|login|user|пользовател|аккаунт)\s*[:=—-]?\s*$", before))
        if not (email_ctx or word_ctx):
            continue
        if re.match(r"(?i)(and|or|или|и|http|https|www|ru|com|net|org|dev|да|нет)$", val):
            continue
        line_no = text[: m.start()].count("\n")
        login = left.strip("<>") if "@" in left else clean_login(left)
        add(val, "login/password", line_no, lines[line_no] if line_no < len(lines) else m.group(0), login=login, key="/")

    # ---------- 9b. «Имя пользователя — X, пароль — Y» / «логин X пароль Y» ----------
    for m in re.finditer(r"(?i)(?:имя пользователя|логин|login|пользователь)\s*[—–:=-]+\s*`?([\w.@-]{2,60})`?[^.\n]{0,40}?парол\w*\s*[—–:=-]+\s*`?([^\s`,;]{3,60})`?", text):
        line_no = text[: m.start()].count("\n")
        add(m.group(2), "user-password-phrase", line_no,
            lines[line_no] if line_no < len(lines) else m.group(0),
            login=clean_login(m.group(1)), key="user/password")

    # ---------- 10. PEM-ключи ----------
    for m in re.finditer(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?-----END \1-----", text, re.S):
        line_no = text[: m.start()].count("\n")
        found.append({
            "value": f"-----BEGIN {m.group(1)}----- … (полный ключ в исходнике, строка {line_no + 1} файла)",
            "type": "pem-private-key",
            "login": "", "key": m.group(1),
            "context": "PEM-блок в тексте страницы",
            "project": project, "title": title, "slug": slug, "url": page_url,
            "service": nearby_url(lines, line_no),
            "section": section_of(lines, line_no), "line": line_no + 1,
        })

    # ---------- 11. URL с логином/паролем ----------
    for m in re.finditer(r"https?://([^/\s:@]+):([^/\s@]+)@", text):
        line_no = text[: m.start()].count("\n")
        add(m.group(2), "url-password", line_no, lines[line_no] if line_no < len(lines) else m.group(0),
            login=m.group(1), key="url")

    return found


def dedupe(items: list[dict]) -> list[dict]:
    """Убирает точные дубли (та же страница + то же значение + тот же тип)."""
    seen = set()
    out = []
    for it in items:
        k = (it["project"], it["slug"], it["type"], it["value"], it.get("line"))
        if k in seen:
            continue
        seen.add(k)
        out.append(it)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", default=str(NO_REDACT))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--no-csv", action="store_true")
    args = ap.parse_args()

    src = Path(args.src)
    if not src.exists():
        raise SystemExit(f"нет {src}: сначала соберите невычищенные страницы (см. docstring)")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    # нормализованные индексы: какие значения встречаются и где
    all_items: list[dict] = []
    per_project = Counter()
    projects = sorted(d.name for d in src.iterdir() if d.is_dir())
    for project in projects:
        manifest = load_manifest(project)
        title_map = {p["slug"]: p["title"] for p in manifest.get("pages", [])}
        for md in sorted((src / project / "pages").glob("*.md")):
            items = dedupe(harvest_file(md, project, title_map))
            for it in items:
                it["value_sha1"] = __import__("hashlib").sha1(it["value"].encode()).hexdigest()[:12]
            all_items.extend(items)
            per_project[project] += len(items)

    # группировка по значению: где ещё встречается (повторное использование)
    by_value: dict[str, list[dict]] = defaultdict(list)
    for it in all_items:
        key = norm_value(it["value"]).lower()
        by_value[key].append(it)
    for key, group in by_value.items():
        pages = {(g["project"], g["slug"]) for g in group}
        for g in group:
            g["value_pages_count"] = len(pages)
            g["value_occurrences"] = len(group)

    # файлы вывода
    jsonl = out_dir / "secrets.jsonl"
    with jsonl.open("w", encoding="utf-8") as f:
        for it in all_items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")

    if not args.no_csv:
        csv_path = out_dir / "secrets.csv"
        cols = ["project", "title", "section", "line", "type", "key", "login", "value",
                "service", "value_pages_count", "context", "url"]
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for it in sorted(all_items, key=lambda x: (x["project"], x["title"], x["line"])):
                w.writerow(it)

    # сводка
    by_type = Counter(it["type"].split(":")[0] for it in all_items)
    values = Counter(norm_value(it["value"]).lower() for it in all_items)
    reused = {v: n for v, n in values.items() if n > 1}
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": str(src),
        "total_findings": len(all_items),
        "unique_values": len(values),
        "reused_values": len(reused),
        "by_type": dict(by_type.most_common()),
        "by_project": dict(per_project.most_common()),
        "top_reused": [{"value": v if len(v) < 40 else v[:20] + "…", "count": n} for v, n in values.most_common(15) if n > 1],
        "top_keys": dict(Counter(it["key"] for it in all_items if it.get("key")).most_common(15)),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps({"total_findings": len(all_items), "unique_values": len(values),
                      "reused_values": len(reused), "by_type": summary["by_type"]}, ensure_ascii=False, indent=1))
    print("Файлы:", jsonl, out_dir / "secrets.csv", out_dir / "summary.json")


if __name__ == "__main__":
    main()
