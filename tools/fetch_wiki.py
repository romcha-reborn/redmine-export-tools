#!/usr/bin/env python3
"""Выгрузка вики Redmine в локальное хранилище (raw/wiki).

Для каждой страницы сохраняет:
  pages/<slug>.json  — ответ API (метаданные, сырой Textile, вложения)
  html/<slug>.html   — HTML-рендер страницы самим Redmine (для конвертации)
  files/<id>__<имя>  — файлы вложений

Использование:
    python3 tools/fetch_wiki.py --project myproject
    python3 tools/fetch_wiki.py --project myproject --project otherproject
    python3 tools/fetch_wiki.py --all
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from redmine_api import ROOT, Redmine, client_from_env

RAW_DIR = ROOT / "raw" / "wiki"
_print_lock = threading.Lock()


def log(*args) -> None:
    with _print_lock:
        print(*args, flush=True)


SLUG_RE = re.compile(r"[^\w.-]+", re.UNICODE)


def slugify(title: str, max_len: int = 120) -> str:
    s = SLUG_RE.sub("_", title).strip("._")
    s = re.sub(r"_{2,}", "_", s)
    return s[:max_len].rstrip("._") or "page"


def safe_filename(name: str) -> str:
    """Имя файла для ФС: убираем только то, что реально ломает путь."""
    name = name.replace("/", "_").replace("\\", "_").replace("\x00", "")
    return name.strip() or "file"


def parse_attachment_id(url: str) -> int | None:
    m = re.match(r"^/attachments/(?:download/|thumbnail/)?(\d+)(?:/|$)", url or "")
    if m:
        return int(m.group(1))
    m = re.match(r"^https?://[^/]+/attachments/(?:download/|thumbnail/)?(\d+)(?:/|$)", url or "")
    return int(m.group(1)) if m else None


class Fetcher:
    def __init__(self, rm: Redmine, out_dir: Path, workers: int = 4, use_html: bool = True,
                 download_attachments: bool = True) -> None:
        self.rm = rm
        self.out_dir = out_dir
        self.workers = workers
        self.use_html = use_html
        self.download_attachments = download_attachments
        self.attachment_bytes = 0
        self.attachment_count = 0
        self.failed: list[dict] = []

    # ---------- проекты ----------
    def list_wiki_projects(self) -> list[str]:
        projects, offset = [], 0
        while True:
            st, body, _ = self.rm.get("projects.json", {"limit": 100, "offset": offset})
            if st != 200 or not body:
                raise SystemExit(f"projects.json -> HTTP {st}")
            batch = body.get("projects", [])
            projects.extend(p["identifier"] for p in batch)
            if len(batch) < 100:
                break
            offset += 100
        result = []
        for ident in projects:
            st, body, _ = self.rm.get(f"projects/{ident}/wiki/index.json", {"limit": 500})
            if st == 200 and body and body.get("wiki_pages"):
                result.append(ident)
        return result

    def wiki_index(self, project: str) -> list[dict]:
        st, body, _ = self.rm.get(f"projects/{project}/wiki/index.json", {"limit": 500})
        if st != 200 or not body:
            return []
        return body.get("wiki_pages", [])

    # ---------- одна страница ----------
    def fetch_page(self, project: str, meta: dict, proj_dir: Path, slug: str) -> dict:
        title = meta["title"]
        quoted = urllib.parse.quote(title, safe="")
        page: dict = {"title": title, "slug": slug, "parent": (meta.get("parent") or {}).get("title"),
                      "version": meta.get("version"), "updated_on": meta.get("updated_on"),
                      "attachments": [], "html": False, "errors": []}

        json_path = proj_dir / "pages" / f"{slug}.json"
        html_path = proj_dir / "html" / f"{slug}.html"

        # 1) JSON страницы
        st, body, _ = self.rm.get(f"projects/{project}/wiki/{quoted}.json", {"include": "attachments"})
        if st == 200 and body and body.get("wiki_page"):
            wp = body["wiki_page"]
            if not json_path.exists() or json_path.stat().st_size == 0:
                json_path.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
            page["author"] = (wp.get("author") or {}).get("name")
            page["created_on"] = wp.get("created_on")
            page["updated_on"] = wp.get("updated_on") or page.get("updated_on")
            page["version"] = wp.get("version", page.get("version"))
            page["text_chars"] = len(wp.get("text") or "")
            page["raw_text"] = wp.get("text") or ""
            atts = wp.get("attachments") or []
        else:
            page["errors"].append(f"json HTTP {st}")
            atts = []

        # 2) HTML-рендер (со страницы Redmine, не из API)
        if self.use_html:
            st, _body, resp = self.rm.get(f"projects/{project}/wiki/{quoted}")
            if st == 200 and resp is not None and "html" in (resp.headers.get("content-type") or ""):
                if not html_path.exists() or html_path.stat().st_size == 0:
                    html_path.write_text(resp.text, encoding="utf-8")
                page["html"] = True
            else:
                page["errors"].append(f"html HTTP {st}")

        # 3) вложения страницы
        if self.download_attachments:
            for a in atts:
                info = self._download_attachment(project, proj_dir, a)
                page["attachments"].append(info)

        page.pop("raw_text", None)
        return page

    def _download_attachment(self, project: str, proj_dir: Path, a: dict) -> dict:
        att_id = a["id"]
        fname = safe_filename(a.get("filename") or f"{att_id}.bin")
        local = proj_dir / "files" / f"{att_id}__{fname}"
        info = {"id": att_id, "filename": a.get("filename"), "filesize": a.get("filesize"),
                "content_type": a.get("content_type"), "path": str(local.relative_to(self.out_dir)),
                "downloaded": False}
        if local.exists() and local.stat().st_size == (a.get("filesize") or local.stat().st_size):
            info["downloaded"] = True
            return info
        if not self.download_attachments:
            return info
        url = a.get("content_url")
        if not url:
            return info
        for attempt in range(3):
            try:
                r = self.rm.session.get(url, timeout=120)
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    info["error"] = str(exc)[:200]
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code == 200:
                local.parent.mkdir(parents=True, exist_ok=True)
                tmp = local.with_suffix(local.suffix + ".part")
                tmp.write_bytes(r.content)
                tmp.replace(local)
                info["downloaded"] = True
                info["sha1"] = hashlib.sha1(r.content).hexdigest()
                info["bytes"] = len(r.content)
                self.attachment_bytes += len(r.content)
                self.attachment_count += 1
                return info
            if r.status_code in (403, 404):
                info["error"] = f"HTTP {r.status_code}"
                return info
            time.sleep(1.0 * (attempt + 1))
        info.setdefault("error", "download failed")
        return info

    # ---------- проект ----------
    def fetch_project(self, project: str) -> dict:
        proj_dir = self.out_dir / project
        for sub in ("pages", "html", "files"):
            (proj_dir / sub).mkdir(parents=True, exist_ok=True)
        index = self.wiki_index(project)
        if not index:
            log(f"[{project}] вики пуста")
            return {"project": project, "pages": 0}

        # slug-и с защитой от коллизий
        used: dict[str, str] = {}
        jobs = []
        for meta in index:
            slug = slugify(meta["title"])
            if slug in used and used[slug] != meta["title"]:
                n = 2
                while f"{slug}-{n}" in used:
                    n += 1
                slug = f"{slug}-{n}"
            used[slug] = meta["title"]
            jobs.append((meta, slug))

        log(f"[{project}] страниц: {len(index)}; качаю (workers={self.workers})...")
        entries: list[dict] = []
        done = 0
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futs = {pool.submit(self.fetch_page, project, meta, proj_dir, slug): meta for meta, slug in jobs}
            for fut in as_completed(futs):
                meta = futs[fut]
                done += 1
                try:
                    entry = fut.result()
                except Exception as exc:  # noqa: BLE001
                    entry = {"title": meta["title"], "slug": slugify(meta["title"]), "errors": [str(exc)[:200]]}
                    self.failed.append({"project": project, "title": meta["title"], "error": str(exc)[:200]})
                entries.append(entry)
                if done % 20 == 0 or done == len(jobs):
                    log(f"  [{project}] {done}/{len(jobs)}  ({time.time() - t0:.0f} c)")

        # external attachments: id из HTML, которых нет среди вложений страниц
        known_ids = {a["id"] for e in entries for a in e.get("attachments", [])}
        extra_ids: set[int] = set()
        for e in entries:
            hp = proj_dir / "html" / f"{e['slug']}.html"
            if hp.exists():
                txt = hp.read_text(encoding="utf-8", errors="replace")
                for m in re.finditer(r"/attachments/(?:download/|thumbnail/)?(\d+)", txt):
                    aid = int(m.group(1))
                    if aid not in known_ids:
                        extra_ids.add(aid)
        if extra_ids and self.download_attachments:
            log(f"[{project}] доп. вложения по ссылкам из HTML: {len(extra_ids)}")
            external = []
            for aid in sorted(extra_ids):
                st, body, _ = self.rm.get(f"attachments/{aid}.json")
                if st == 200 and body and body.get("attachment"):
                    a = body["attachment"]
                    info = self._download_attachment(project, proj_dir, a)
                    external.append(info)
            entries_external = external
        else:
            entries_external = []

        entries.sort(key=lambda e: e["title"])
        manifest = {
            "project": project,
            "fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "pages_count": len(entries),
            "pages": entries,
            "external_attachments": entries_external,
        }
        (proj_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        log(f"[{project}] готово: страниц {len(entries)}, файлов {self.attachment_count}, "
            f"{self.attachment_bytes / 1048576:.1f} МБ")
        return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", action="append", default=[], help="identifier проекта (можно несколько раз)")
    ap.add_argument("--all", action="store_true", help="все проекты, у которых есть вики")
    ap.add_argument("--out", default=str(RAW_DIR))
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--no-html", action="store_true", help="не сохранять HTML-рендер страниц")
    ap.add_argument("--no-attachments", action="store_true", help="не скачивать вложения")
    args = ap.parse_args()

    rm = client_from_env()
    st, body, _ = rm.get("users/current.json")
    if st != 200 or not body:
        raise SystemExit(f"Доступ не принят: users/current.json -> HTTP {st}")
    me = body.get("user", {})
    log(f"Доступ: {me.get('login')} ({me.get('firstname')} {me.get('lastname')})")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    fetcher = Fetcher(rm, out_dir, workers=max(1, args.workers), use_html=not args.no_html,
                      download_attachments=not args.no_attachments)

    if args.all:
        projects = fetcher.list_wiki_projects()
    else:
        projects = args.project
    if not projects:
        raise SystemExit("Укажите --project <identifier> или --all.")

    overall = []
    for ident in projects:
        manifest = fetcher.fetch_project(ident)
        overall.append({"project": ident, "pages": manifest.get("pages_count", 0)})

    idx = {"fetched_at": time.strftime("%Y-%m-%d %H:%M:%S"), "projects": overall}
    (out_dir / "index.json").write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    if fetcher.failed:
        log(f"\nОшибок по страницам: {len(fetcher.failed)}")
        for f in fetcher.failed[:20]:
            log("  ", f)
    log("\nИтог:", json.dumps(overall, ensure_ascii=False))
    log(f"Каталог: {out_dir}")


if __name__ == "__main__":
    main()
