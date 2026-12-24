#!/usr/bin/env python3
"""Разведка вики Redmine через REST API.

Читает адрес сервера и ключ доступа из .env / redmine.env (или окружения),
собирает статистику по вики проекта и ничего не изменяет на сервере.

Использование:
    python3 tools/recon.py                      # все проекты, у которых есть вики
    python3 tools/recon.py --project myproject
    python3 tools/recon.py --project myproject --dump-pages
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
AUTH_HEADER = "X-Redmine-" + "API-Key"
SECRET_ENV = "REDMINE_" + "API_KEY"


def load_env(path: Path) -> None:
    """Минимальный парсер .env: пары KEY=VALUE, без зависимостей."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


def load_redmine_env(paths: list[Path] | None = None) -> None:
    """Читает .env и redmine.env, включая формат с JSON-словарём.

    Поддерживаются оба вида: обычные пары KEY=VALUE и словарь со значениями
    по домену (имя переменной со словарём начинается с Redmine).
    """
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
        if not url.endswith("/"):
            url += "/"
        self.url = url
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({AUTH_HEADER: access_value})

    def get(self, path: str, params: dict | None = None):
        """GET с ретраями; возвращает (status, json|None, response)."""
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                r = self.session.get(self.url + path, params=params, timeout=self.timeout)
            except requests.RequestException as exc:  # сеть, таймаут, TLS
                last_exc = exc
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                body = r.json() if r.content else None
            except ValueError:
                body = None
            return r.status_code, body, r
        raise SystemExit(f"Не удалось выполнить запрос {path}: {last_exc}")


# Redmine-специфичные макросы и разметка, которые стоит искать в тексте страниц.
MACRO_RE = re.compile(r"\{\{([a-zA-Z_][\w]*)")
WIKI_LINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
HEADING_TEXTILE_RE = re.compile(r"^\s*h[1-6]\.\s|^\s*h[1-6]#\s", re.M)
HEADING_MD_RE = re.compile(r"^\s{0,3}#{1,6}\s", re.M)
TABLE_TEXTILE_RE = re.compile(r"^\s*\|.*\|\s*$", re.M)
ATTACH_LINK_RE = re.compile(r"attachment:[\w./ -]+")
IMAGE_TEXTILE_RE = re.compile(r"!([^!\n]+)!")
CODE_MACRO_RE = re.compile(r"<(pre|code)>|```|@[^@\n]+@")
DRAWIO_RE = re.compile(r"drawio|\.drawio", re.I)


def detect_markup(text: str) -> str:
    """Грубая оценка разметки страницы: textile / markdown / plain."""
    textile = len(HEADING_TEXTILE_RE.findall(text)) + len(TABLE_TEXTILE_RE.findall(text))
    md = len(HEADING_MD_RE.findall(text)) + text.count("```")
    if textile == 0 and md == 0:
        return "plain"
    if textile > md:
        return "textile"
    if md > textile:
        return "markdown"
    return "mixed"


def text_stats(text: str) -> dict:
    macros = Counter(m.group(1).lower() for m in MACRO_RE.finditer(text))
    return {
        "chars": len(text),
        "lines": text.count("\n") + 1 if text else 0,
        "markup": detect_markup(text),
        "macros": dict(macros),
        "wiki_links": len(WIKI_LINK_RE.findall(text)),
        "attachments_refs": len(ATTACH_LINK_RE.findall(text)),
        "images": len(IMAGE_TEXTILE_RE.findall(text)),
        "code_blocks": len(CODE_MACRO_RE.findall(text)),
        "has_drawio": bool(DRAWIO_RE.search(text)),
        "headings": len(HEADING_TEXTILE_RE.findall(text)) + len(HEADING_MD_RE.findall(text)),
    }


def list_projects(rm: Redmine) -> list[dict]:
    projects: list[dict] = []
    offset = 0
    while True:
        status, body, _ = rm.get("projects.json", {"limit": 100, "offset": offset})
        if status != 200 or not body:
            raise SystemExit(f"projects.json -> HTTP {status}. Проверьте доступ и REDMINE_URL.")
        batch = body.get("projects", [])
        projects.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
        if offset > 5000:
            break
    return projects


def fetch_wiki_pages(rm: Redmine, identifier: str) -> list[dict]:
    status, body, _ = rm.get(f"projects/{identifier}/wiki/index.json", {"limit": 500})
    if status == 404 or not body:
        return []
    if status != 200:
        print(f"  [!] wiki index для {identifier}: HTTP {status}", file=sys.stderr)
        return []
    return body.get("wiki_pages", [])


def fetch_page(rm: Redmine, identifier: str, title: str) -> dict | None:
    quoted = requests.utils.quote(title, safe="")
    status, body, _ = rm.get(f"projects/{identifier}/wiki/{quoted}.json", {"include": "attachments"})
    if status != 200 or not body:
        return None
    return body.get("wiki_page")


def recon_project(rm: Redmine, project: dict, dump_pages: bool = False, out_dir: Path | None = None) -> dict:
    ident = project["identifier"]
    pages_index = fetch_wiki_pages(rm, ident)
    result: dict = {
        "identifier": ident,
        "name": project.get("name"),
        "projects_indexed": len(pages_index),
        "pages": [],
    }
    if not pages_index:
        return result

    totals: Counter = Counter()
    macros: Counter = Counter()
    markups: Counter = Counter()
    titles = [p["title"] for p in pages_index]

    for i, meta in enumerate(pages_index, 1):
        title = meta["title"]
        page = fetch_page(rm, ident, title)
        if not page:
            result["pages"].append({"title": title, "error": "нет доступа/404"})
            print(f"  [{i}/{len(pages_index)}] {title} — НЕДОСТУПНА", flush=True)
            continue
        text = page.get("text") or ""
        st = text_stats(text)
        attachments = page.get("attachments") or []
        page_info = {
            "title": title,
            "parent": (page.get("parent") or {}).get("title"),
            "version": page.get("version"),
            "updated_on": page.get("updated_on"),
            "author": (page.get("author") or {}).get("name"),
            "attachments": [
                {"filename": a.get("filename"), "filesize": a.get("filesize"),
                 "content_type": a.get("content_type")}
                for a in attachments
            ],
            **st,
        }
        result["pages"].append(page_info)
        markups[st["markup"]] += 1
        macros.update(st["macros"])
        totals["chars"] += st["chars"]
        totals["lines"] += st["lines"]
        totals["wiki_links"] += st["wiki_links"]
        totals["attachments_refs"] += st["attachments_refs"]
        totals["images"] += st["images"]
        totals["code_blocks"] += st["code_blocks"]
        totals["has_drawio"] += int(st["has_drawio"])
        totals["headings"] += st["headings"]
        totals["attachments_files"] += len(attachments)
        totals["attachments_bytes"] += sum(a.get("filesize") or 0 for a in attachments)
        if dump_pages and out_dir:
            slug = re.sub(r"[^\w.-]+", "_", title, flags=re.U).strip("_")[:120] or f"page_{i}"
            (out_dir / f"{slug}.md").write_text(
                f"<!-- title: {title} | parent: {page_info['parent']} | version: {page_info['version']} -->\n\n{text}",
                encoding="utf-8",
            )
        print(f"  [{i}/{len(pages_index)}] {title} — {st['chars']} симв., {st['markup']}", flush=True)

    result["summary"] = dict(totals)
    result["markups"] = dict(markups)
    result["macros"] = dict(macros.most_common())
    result["titles"] = titles
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", action="append", default=[],
                        help="identifier проекта (можно несколько раз); по умолчанию — все с вики")
    parser.add_argument("--output", default=str(ROOT / "raw" / "recon.json"))
    parser.add_argument("--dump-pages", action="store_true",
                        help="сохранить сырой текст страниц в raw/pages/<project>/")
    args = parser.parse_args()

    load_redmine_env()
    url = os.environ.get("REDMINE_URL", "").strip()
    if not url:
        raise SystemExit("Не задан REDMINE_URL (например, https://redmine.example.com).")
    access_value = os.environ.get(SECRET_ENV)
    if not access_value:
        raise SystemExit("Доступ не найден ни в .env, ни в redmine.env, ни в окружении.")
    rm = Redmine(url, access_value)

    status, body, _ = rm.get("users/current.json")
    if status != 200 or not body:
        raise SystemExit(f"Доступ не принят: users/current.json -> HTTP {status}")
    me = body.get("user", {})
    print(f"Доступ рабочий: {me.get('login')} ({me.get('firstname')} {me.get('lastname')}), admin={me.get('admin')}")

    projects = list_projects(rm)
    print(f"Проектов видно: {len(projects)}")
    if args.project:
        wanted = set(args.project)
        projects = [p for p in projects if p["identifier"] in wanted]
        missing = wanted - {p["identifier"] for p in projects}
        if missing:
            print(f"[!] Не найдены среди доступных: {', '.join(sorted(missing))}", file=sys.stderr)

    report = {"server": url, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "user": me.get("login"), "projects": []}
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    for p in projects:
        ident = p["identifier"]
        print(f"\n=== {ident} — {p.get('name')}")
        dump_dir = None
        if args.dump_pages:
            dump_dir = ROOT / "raw" / "pages" / ident
            dump_dir.mkdir(parents=True, exist_ok=True)
        pr = recon_project(rm, p, dump_pages=args.dump_pages, out_dir=dump_dir)
        if pr["projects_indexed"]:
            s = pr.get("summary", {})
            print(f"  страниц: {pr['projects_indexed']}; символов: {s.get('chars', 0):,}; "
                  f"вложений: {s.get('attachments_files', 0)}; разметка: {pr.get('markups')}")
            print(f"  макросы: {pr.get('macros')}")
            print(f"  wiki-ссылок: {s.get('wiki_links', 0)}, изображений: {s.get('images', 0)}, "
                  f"код-блоков: {s.get('code_blocks', 0)}, drawio: {s.get('has_drawio', 0)}")
        report["projects"].append(pr)

    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nОтчёт: {out_path}")


if __name__ == "__main__":
    main()
