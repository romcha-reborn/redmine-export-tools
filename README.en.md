# Redmine Wiki Toolkit

[Русский](README.md) | **English**

A set of scripts for exporting a Redmine wiki to clean Markdown and preparing a corpus for training
a local model (or RAG): export via REST API, conversion, link rewriting, secret redaction,
a separate credential registry, and dataset assembly.

Works with **any** Redmine instance that has the REST API enabled (Administration → Settings → API)
and a user with access to the required projects. The scripts never modify anything on the server — GET only.

## What it does

| Step | Script | Output |
|---|---|---|
| Reconnaissance | `tools/recon.py` | wiki statistics: pages, markup, macros, attachments |
| Export | `tools/fetch_wiki.py` | `raw/wiki/<project>/`: rendered page HTML + JSON + all attachments |
| Conversion | `tools/convert_wiki.py` | `wiki_md/<project>/pages/*.md` + copies of attachments |
| Secret registry | `tools/extract_secrets.py`, `tools/sweep_redact.py` | `seclib/` — structured list of passwords/logins (for audit) |
| Dataset | `tools/build_dataset.py` | `dataset/pages.jsonl`, `dataset/chunks.jsonl` |

Key design decisions:

- Conversion is based on **Redmine's own HTML render** (the page as served by the server), not on raw
  Textile — so all macros (`{{collapse}}`, `{{thumbnail}}`, `{{drawio}}`, `{{include}}`) are already expanded
  by the server. Next, HTML → Markdown via `pandoc`.
- `{{collapse}}` becomes `<details><summary>…</summary>…</details>`.
- `[[Wiki links]]` are rewritten to local `.md` files, including cross-project ones (if the projects were
  exported together) and attachment links (`/attachments/<id>` → `../files/<id>__<name>`).
- Secrets (passwords, tokens, API keys, PEM keys) are **masked in Markdown** (`<redacted>`) and collected
  in parallel into a **separate registry** `seclib/` — so the training corpus stays clean while the list
  of credentials remains available for control/audit.
- The pipeline never deletes or overwrites source data: everything downloaded stays in `raw/`.

## Requirements

- Python 3.10+ and `pip install -r requirements.txt`
- `pandoc` 3.x in `PATH` (for HTML → Markdown conversion)
- `allowlist.txt` — words of your project (brands, domains, names) that must not be masked.
  `sweep_redact.py` takes values from the secret registry and replaces them in Markdown; if a word
  from the registry is actually an ordinary word of your project, add it to `allowlist.txt`
  **before** the first sweep run, otherwise it will be replaced.

```bash
pip install -r requirements.txt
# pandoc: see https://pandoc.org/installing.html
```

On Ubuntu/Debian: `sudo apt install pandoc`. Without root, download a static binary from
https://github.com/jgm/pandoc/releases and put it in `~/.local/bin`.

## Configuration

```bash
cp .env.example .env
# fill in REDMINE_URL and REDMINE_API_KEY
```

`.env`, `redmine.env`, `raw/`, `wiki_md/`, `dataset/`, `seclib/` are already in `.gitignore`.

API key: Redmine → "My account" → "API key". A dedicated user with access only to the required
projects is preferable (not an admin).

## Quick start

```bash
# 1. see what is in the wiki
python3 tools/recon.py --project myproject

# 2. export one project (or --all — all projects that have a wiki)
python3 tools/fetch_wiki.py --project myproject

# 3. convert to Markdown (with secret masking)
python3 tools/convert_wiki.py --project myproject

# 4. (optional) build the credential registry
for p in $(ls raw/wiki | grep -v index.json); do
  python3 tools/convert_wiki.py --project "$p" --no-redact --out-dir-only --out raw/_no_redact
done
python3 tools/extract_secrets.py
python3 tools/sweep_redact.py

# 5. dataset for training / RAG
python3 tools/build_dataset.py
```

Full run across all projects:

```bash
python3 tools/fetch_wiki.py --all --workers 4
for p in $(ls raw/wiki | grep -v index.json); do
  python3 tools/convert_wiki.py --project "$p"
done
# second pass — so cross-project links become local .md files
for p in $(ls raw/wiki | grep -v index.json); do
  python3 tools/convert_wiki.py --project "$p"
done
python3 tools/build_dataset.py
```

## Output

- `raw/wiki/<project>/pages/<slug>.json` — API response (title, version, author, raw Textile, attachments)
- `raw/wiki/<project>/html/<slug>.html` — HTML render of the page by Redmine (intermediate input)
- `raw/wiki/<project>/files/<id>__<name>` — attachments
- `raw/wiki/<project>/manifest.json` — page map (title → slug, attachments)
- `wiki_md/<project>/pages/<slug>.md` — resulting Markdown (GFM)
- `wiki_md/<project>/files/` — copies of attachments referenced by the Markdown
- `seclib/secrets.jsonl`, `secrets.csv`, `summary.json` — credential registry (separate from the dataset!)
- `dataset/pages.jsonl`, `chunks.jsonl`, `stats.json` — dataset

Useful flags:

- `fetch_wiki.py --no-html`, `--no-attachments` — do not download HTML/attachments
- `convert_wiki.py --no-redact` — do not mask secrets (for the registry)
- `convert_wiki.py --out-dir-only` — do not copy attachments (quick build of `.md` only)
- `build_dataset.py --min-chars 200 --chunk-size 1500 --overlap 200`

## Repository layout

```
tools/redmine_api.py     REST API client (retries, reads .env / redmine.env / environment)
tools/recon.py           wiki reconnaissance (statistics, macros, attachments)
tools/fetch_wiki.py      export pages and attachments via the API
tools/convert_wiki.py    HTML → Markdown: links, macros, attachments, secret masking
tools/details.lua        pandoc filter: {{collapse}} → <details>
tools/extract_secrets.py credential registry from unredacted pages
tools/sweep_redact.py    catches values from the registry in wiki_md that the rules missed
tools/build_dataset.py   dataset/pages.jsonl + chunks.jsonl
```

File requirement: `details.lua` must sit next to `convert_wiki.py` (resolved via `ROOT/tools`).

## Wiki language

Export, conversion, and dataset assembly are language-agnostic: the scripts work with a Redmine wiki
in any language. Secret-masking heuristics are tuned for Russian and English labels
(`пароль`/`password`, `логин`/`login`, `токен`/`token`, etc.). For other languages, only universal
patterns are reliably caught (PEM keys, `user:pass@` URLs, JSON `"password": "..."`, tables with a
`Password`/`Secret`/`Token` header, `admin / ...` pairs). Extend the patterns or run with
`--no-redact` and review the result manually.

## Security

- **`seclib/` contains plaintext passwords and tokens.** Store it with the same care as Redmine
  itself; it is in `.gitignore`. Do not publish it.
- `raw/` and `raw/_no_redact/` also contain unredacted text — in `.gitignore`.
- The scripts are read-only (GET) — they create and change nothing on the server.
- Masking is heuristic: after a run, review pages containing the word "password" (or «пароль»)
  and make sure your secret formats were not left exposed. The exception list is `allowlist.txt`.

## License

MIT (see `LICENSE`).
