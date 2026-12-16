# AGENTS.md — legal-agent-harness

Правила для агентов, работающих в этом репозитории.

## Назначение

Калибровка правовых агентов на экспертно-проверенных кейсах. Harness
детерминирован, работает офлайн, только стандартная библиотека.

## Инварианты (не нарушать)

1. **Только stdlib.** Никаких сторонних runtime-зависимостей. `pytest` —
   только для тестов (`[project.optional-dependencies].test`).
2. **Никакой сети.** Адаптеры не делают сетевых запросов. `local-process`
   запускает только переданную пользователем локальную команду, с таймаутом
   и лимитом размера вывода.
3. **Эксперт обязателен.** `final.needs_expert_approval` всегда `true`.
   `approved` — автоматическое совпадение, а не юридическое одобрение.
4. **Точная валидация.** `source` и `expected` проверяются на точный набор
   полей; лишние/пропущенные поля — ошибка.
5. **Политика извлечения.** Для `amendment` действует
   `docs/EXTRACTION-POLICY.md`, собранная по размеченным калибровкам. Норма
   указывается до пункта/подпункта/абзаца, predicate выбирается по формуле
   изменения, доказательство берётся из изменяющего акта. Не выдавайте сноску
   консолидированного текста за цитату изменяющего акта.
6. **Редакция секретов.** Любые события проходят через `Redactor`; токены,
   email, абсолютные локальные пути, ключи `token`/`secret`/`api_key`/`password`
   вырезаются.
7. **Ограниченные повторы.** `max_rounds` по умолчанию `3`; цикл обязан
   завершаться.

## Структура

- `src/legal_agent_harness/core.py` — валидация, события, `run_case`, редакция.
- `src/legal_agent_harness/adapters.py` — `ReplayAdapter`, `LocalProcessAdapter`.
- `src/legal_agent_harness/calibration.py` — импорт размеченных калибровок.
- `src/legal_agent_harness/audit.py` — структурный аудит записей и дубликатов.
- `src/legal_agent_harness/documents.py` — поиск и чтение локального корпуса.
- `scripts/run_harness.py` — CLI (`validate-cases`, `run`, `replay`, `report`,
  `import-calibrations`, `audit-calibrations`, `extract-documents`).
- `schemas/calibration_case.schema.json` — JSON Schema кейса.
- `examples/` — образцы кейсов и ответов.
- `tests/test_harness.py` — модульные тесты (без сети).
- `docs/AMENDMENT-EXTRACTION.md` — профиль извлечения изменений в НПА.
- `docs/EXTRACTION-POLICY.md` — политика извлечения по размеченным данным.
- `docs/CALIBRATION-FINDINGS.md` — сводка калибровочного датасета.
- `docs/DATASET-AUDIT.md` — аудит структуры и дубликатов выгрузки.
- `examples/calibration_cases.jsonl` — кейсы, импортированные из датасета.
- `tools/pravo_scraper.py` — поиск и загрузка актов с publication.pravo.gov.ru
  и IPS pravo.gov.ru/proxy/ips/ (режим `--nd`/`--url`/`--from-html`).
- `tools/pravo_dataset.py` — датасет «норма → изменение» из pravo.gov.ru и
  локальных документов (схема как у norm-change-ru-full).
- `docs/PRAVO-DATASET.md` — описание датасета и ограничений источников.
- `tools/ips_scraper.py` — реализация IPS-режима `pravo_scraper.py`:
  консолидированные редакции (`nd`/`rdk`), кодексы, акты до 2011 г.,
  реестр редакций; выгрузка в формате `pravo_scraper`.
- `tools/ips_pdf.py` — PDF без зависимостей (встроенный TrueType-шрифт).
- `docs/IPS-SCRAPER.md` — описание IPS-загрузчика и ограничений.

## Соглашения

- Язык интерфейса, help и сообщений CLI — русский.
- Публичный API реэкспортируется из `legal_agent_harness/__init__.py`.
- Изменения — минимальным диффом, с сохранением существующего стиля.
- После правок: `python -m pytest -q tests/test_harness.py`.
- Для `source.doc_type=amending_act` действует канонический список типов
  изменения и базовая проверка согласованности дат.

## Запрещено

- Коммитить/пушить без явного запроса.
- Логировать или сохранять секреты и персональные данные.
- Добавлять сетевые вызовы, телеметрию или фоновые процессы.

## Цели публикации

- Hugging Face: `lawful-good-project/legal-agent-calibrations`
- Курс: `visualcomments/ip-law-course`
