# Redmine Wiki Toolkit

**Русский** | [English](README.en.md)

Набор скриптов для выгрузки вики Redmine в чистый Markdown и подготовки корпуса для обучения
локальной модели (или RAG): выгрузка через REST API, конвертация, перелинковка, чистка секретов,
отдельный реестр учётных данных и сборка датасета.

Работает с **любым** Redmine, у которого включён REST API (Администрирование → Настройки → API)
и есть пользователь с доступом к нужным проектам. Скрипты ничего не меняют на сервере — только GET.

## Что делает

| Шаг | Скрипт | Результат |
|---|---|---|
| Разведка | `tools/recon.py` | статистика по вики: страницы, разметка, макросы, вложения |
| Выгрузка | `tools/fetch_wiki.py` | `raw/wiki/<project>/`: HTML-рендер страниц + JSON + все вложения |
| Конвертация | `tools/convert_wiki.py` | `wiki_md/<project>/pages/*.md` + копии вложений |
| Реестр секретов | `tools/extract_secrets.py`, `tools/sweep_redact.py` | `seclib/` — структурированный список паролей/логинов (для аудита) |
| Датасет | `tools/build_dataset.py` | `dataset/pages.jsonl`, `dataset/chunks.jsonl` |

Ключевые решения:

- Конвертация идёт **по HTML-рендеру самого Redmine** (страница отдаётся сервером), а не по сырому
  Textile — так все макросы (`{{collapse}}`, `{{thumbnail}}`, `{{drawio}}`, `{{include}}`) уже раскрыты
  сервером. Дальше HTML → Markdown через `pandoc`.
- `{{collapse}}` превращается в `<details><summary>…</summary>…</details>`.
- `[[Wiki-ссылки]]` переписываются на локальные `.md`, включая кросс-проектные (если проекты выгружены
  вместе) и ссылки на вложения (`/attachments/<id>` → `../files/<id>__<имя>`).
- Секреты (пароли, токены, api-key, PEM-ключи) **маскируются в Markdown** (`<redacted>`) и параллельно
  собираются в **отдельный реестр** `seclib/` — так сырьё для обучения чистое, а список доступов
  остаётся для контроля/аудита.
- Конвейер не удаляет и не перезаписывает исходники: всё скачанное остаётся в `raw/`.

## Требования

- Python 3.10+ и `pip install -r requirements.txt`
- `pandoc` 3.x в `PATH` (для конвертации HTML → Markdown)
- `allowlist.txt` — слова вашего проекта (бренды, домены, имена), которые нельзя маскировать.
  `sweep_redact.py` берёт значения из реестра секретов и заменяет их в Markdown; если слово
  из реестра — на самом деле обычное слово вашего проекта, впишите его в `allowlist.txt`
  **до** первого запуска sweep, иначе оно попадёт под замену.

```bash
pip install -r requirements.txt
# pandoc: см. https://pandoc.org/installing.html
```

На Ubuntu/Debian: `sudo apt install pandoc`. Без root можно взять статический бинарник
с https://github.com/jgm/pandoc/releases и положить в `~/.local/bin`.

## Настройка

```bash
cp .env.example .env
# впишите REDMINE_URL и REDMINE_API_KEY
```

`.env`, `redmine.env`, `raw/`, `wiki_md/`, `dataset/`, `seclib/` уже в `.gitignore`.

Ключ API: Redmine → «Моя страница» → «API-ключ доступа». Лучше отдельный пользователь
с доступом только к нужным проектам (не админ).

## Быстрый старт

```bash
# 1. что есть в вики
python3 tools/recon.py --project myproject

# 2. выгрузить один проект (или --all — все проекты, где есть вики)
python3 tools/fetch_wiki.py --project myproject

# 3. сконвертировать в Markdown (с маскированием секретов)
python3 tools/convert_wiki.py --project myproject

# 4. (опционально) собрать реестр учётных данных
for p in $(ls raw/wiki | grep -v index.json); do
  python3 tools/convert_wiki.py --project "$p" --no-redact --out-dir-only --out raw/_no_redact
done
python3 tools/extract_secrets.py
python3 tools/sweep_redact.py

# 5. датасет для обучения / RAG
python3 tools/build_dataset.py
```

Полный цикл по всем проектам:

```bash
python3 tools/fetch_wiki.py --all --workers 4
for p in $(ls raw/wiki | grep -v index.json); do
  python3 tools/convert_wiki.py --project "$p"
done
# повторный проход — чтобы кросс-проектные ссылки стали локальными .md
for p in $(ls raw/wiki | grep -v index.json); do
  python3 tools/convert_wiki.py --project "$p"
done
python3 tools/build_dataset.py
```

## Что получается

- `raw/wiki/<project>/pages/<slug>.json` — ответ API (заголовок, версия, автор, сырой Textile, вложения)
- `raw/wiki/<project>/html/<slug>.html` — HTML-рендер страницы от Redmine (промежуточный вход)
- `raw/wiki/<project>/files/<id>__<имя>` — вложения
- `raw/wiki/<project>/manifest.json` — карта страниц (title → slug, вложения)
- `wiki_md/<project>/pages/<slug>.md` — готовый Markdown (GFM)
- `wiki_md/<project>/files/` — копии вложений, на которые ссылается Markdown
- `seclib/secrets.jsonl`, `secrets.csv`, `summary.json` — реестр доступов (отдельно от датасета!)
- `dataset/pages.jsonl`, `chunks.jsonl`, `stats.json` — датасет

Полезные флаги:

- `fetch_wiki.py --no-html`, `--no-attachments` — не качать HTML/вложения
- `convert_wiki.py --no-redact` — не маскировать секреты (для реестра)
- `convert_wiki.py --out-dir-only` — не копировать вложения (быстрая сборка только `.md`)
- `build_dataset.py --min-chars 200 --chunk-size 1500 --overlap 200`

## Устройство

```
tools/redmine_api.py     клиент REST API (ретраи, чтение .env / redmine.env / окружения)
tools/recon.py           разведка вики (статистика, макросы, вложения)
tools/fetch_wiki.py      выгрузка страниц и вложений через API
tools/convert_wiki.py    HTML → Markdown: ссылки, макросы, вложения, маскирование секретов
tools/details.lua        pandoc-фильтр {{collapse}} → <details>
tools/extract_secrets.py реестр учётных данных из невычищенных страниц
tools/sweep_redact.py    добивает в wiki_md значения из реестра, не пойманные правилами
tools/build_dataset.py   dataset/pages.jsonl + chunks.jsonl
```

Требования к файлам: `details.lua` должен лежать рядом с `convert_wiki.py` (берётся по `ROOT/tools`).

## Язык вики

Выгрузка, конвертация и сборка датасета не зависят от языка вики — скрипты работают с Redmine
на любом языке. Эвристики маскирования секретов рассчитаны на русские и английские подписи
(`пароль`/`password`, `логин`/`login`, `токен`/`token` и т.п.). Для других языков надёжно
распознаются только универсальные форматы (PEM-ключи, URL `user:pass@`, JSON `"password": "..."`,
таблицы с заголовком `Password`/`Secret`/`Token`, пары `admin / ...`). Дополните шаблоны
или запускайте с `--no-redact` и проверяйте результат вручную.

## Безопасность

- **`seclib/` — это открытые пароли и токены.** Храните с теми же мерами, что и сам Redmine;
  он в `.gitignore`. Не выкладывайте.
- `raw/` и `raw/_no_redact/` тоже содержат невычищенные тексты — в `.gitignore`.
- Скрипты только читают (GET) — ничего не создают и не меняют на сервере.
- Маскирование эвристическое: после прогона просмотрите страницы со словом «пароль» и убедитесь,
  что ваши форматы секретов не остались открытыми. Список слов-исключений — `allowlist.txt`.

## Лицензия

MIT (см. `LICENSE`).
