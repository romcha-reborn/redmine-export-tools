#!/usr/bin/env python3
"""Сборка датасета из сконвертированного Markdown (wiki_md/<project>/pages/*.md).

Два выхода в dataset/:
  pages.jsonl  — одна запись на страницу: метаданные + полный текст (для continued pretraining)
  chunks.jsonl — чанки ~1500 символов с перекрытием (для RAG / обучения с контекстом)
  stats.json   — сводка

Запуск:
    python3 tools/build_dataset.py
    python3 tools/build_dataset.py --min-chars 200 --chunk-size 1500 --overlap 200
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WIKI_MD = ROOT / "wiki_md"
BASE_URL = os.environ.get("REDMINE_URL", "").strip().rstrip("/") or "https://redmine.example.com"
OUT = ROOT / "dataset"


def load_manifest(project: str) -> dict:
    p = ROOT / "raw" / "wiki" / project / "manifest.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def split_chunks(text: str, size: int, overlap: int) -> list[str]:
    """Режет по абзацам, стараясь не разрывать слова и блоки кода."""
    text = text.strip()
    if len(text) <= size:
        return [text] if text else []
    parts: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + size, n)
        if end < n:
            cut = text.rfind("\n\n", start + size // 2, end)
            if cut == -1:
                cut = text.rfind("\n", start + size // 2, end)
            if cut == -1:
                cut = text.rfind(" ", start + size // 2, end)
            if cut > start:
                end = cut
        chunk = text[start:end].strip()
        if chunk:
            parts.append(chunk)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return parts


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--min-chars", type=int, default=120, help="страницы короче — пропускать")
    ap.add_argument("--chunk-size", type=int, default=1500)
    ap.add_argument("--overlap", type=int, default=200)
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    projects = sorted(d.name for d in WIKI_MD.iterdir() if (d / "pages").is_dir()) if WIKI_MD.exists() else []
    if not projects:
        raise SystemExit(f"Нет сконвертированных проектов в {WIKI_MD}")

    pages_f = (out_dir / "pages.jsonl").open("w", encoding="utf-8")
    chunks_f = (out_dir / "chunks.jsonl").open("w", encoding="utf-8")
    stats = Counter()
    per_project: dict[str, Counter] = {}

    for project in projects:
        manifest = load_manifest(project)
        meta_by_slug = {p["slug"]: p for p in manifest.get("pages", [])}
        st = per_project.setdefault(project, Counter())
        for md in sorted((WIKI_MD / project / "pages").glob("*.md")):
            slug = md.stem
            text = md.read_text(encoding="utf-8")
            meta = meta_by_slug.get(slug, {})
            title = meta.get("title") or slug
            chars = len(text)
            if chars < args.min_chars:
                st["skipped_short"] += 1
                continue
            pid = hashlib.sha1(f"{project}/{slug}".encode()).hexdigest()[:12]
            row = {
                "id": pid,
                "project": project,
                "title": title,
                "slug": slug,
                "parent": meta.get("parent"),
                "url": f"{BASE_URL}/projects/{project}/wiki/{title.replace(' ', '_')}",
                "updated_on": meta.get("updated_on"),
                "author": meta.get("author"),
                "version": meta.get("version"),
                "chars": chars,
                "text": text,
            }
            pages_f.write(json.dumps(row, ensure_ascii=False) + "\n")
            stats["pages"] += 1
            stats["chars"] += chars
            st["pages"] += 1
            st["chars"] += chars
            for i, chunk in enumerate(split_chunks(text, args.chunk_size, args.overlap)):
                chunks_f.write(json.dumps({
                    "id": f"{pid}-{i:03d}",
                    "page_id": pid,
                    "project": project,
                    "title": title,
                    "url": row["url"],
                    "updated_on": row["updated_on"],
                    "chunk_index": i,
                    "chars": len(chunk),
                    "text": chunk,
                }, ensure_ascii=False) + "\n")
                stats["chunks"] += 1
    pages_f.close()
    chunks_f.close()

    summary = {
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "min_chars": args.min_chars,
        "chunk_size": args.chunk_size,
        "overlap": args.overlap,
        "total": dict(stats),
        "projects": {k: dict(v) for k, v in per_project.items()},
    }
    (out_dir / "stats.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"pages": stats["pages"], "chunks": stats["chunks"], "chars": stats["chars"],
                      "projects": len(projects)}, ensure_ascii=False))
    print("Файлы:", out_dir / "pages.jsonl", out_dir / "chunks.jsonl", "| сводка:", out_dir / "stats.json")


if __name__ == "__main__":
    main()
