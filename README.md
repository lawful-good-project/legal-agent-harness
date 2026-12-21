# legal-agent-harness

[![Открыть ноутбук в Google Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/lawful-good-project/legal-agent-harness/blob/main/notebooks/law_extract_fixed.ipynb)

Минимальный рабочий harness для **калибровки правовых агентов** на наборе
экспертно-проверенных кейсов. Только стандартная библиотека Python, без сети.

Harness задаёт жёсткий формат кейса (источник + ожидаемое извлечение), прогоняет
агента через ограниченное число раундов повтора, фиксирует события жизненного
цикла и **всегда требует экспертного одобрения** финального результата.

## Возможности

- Строгая валидация кейсов: точный набор полей `source` и `expected`.
- Экспорт всех поправок графа в отдельные JSONL-кейсы для проверки экспертом.
- События прогона: `task` → `agent_answer` → `validator_feedback` →
  `expert_review` → `final`.
- Ограниченное число раундов повтора (по умолчанию `3`).
- `final.needs_expert_approval` всегда `true` — автоматического одобрения нет.
- Редакция секретов: токены, email, номера телефонов и ключи вида
  `token`/`secret`/`api_key` вырезаются из событий.
- Два адаптера: `replay` (заготовленные JSON-ответы) и `local-process`
  (только локальный процесс, с таймаутом и лимитом размера вывода).
  Скрытых сетевых вызовов нет.
- Политика извлечения `docs/EXTRACTION-POLICY.md` собрана по размеченному
  датасету `lawful-good-project/legal-agent-calibrations`.
- Поиск и скачивание актов с `publication.pravo.gov.ru` — отдельный инструмент
  `tools/pravo_scraper.py
tools/pravo_dataset.py`; harness остаётся офлайн.
- Работа с уже скачанными актами в каталоге, всех его субдиректориях или
  нескольких перечисленных каталогах — `extract-documents`.

## Структура

```
README.md
AGENTS.md
pyproject.toml
schemas/calibration_case.schema.json
src/legal_agent_harness/__init__.py
src/legal_agent_harness/core.py
src/legal_agent_harness/adapters.py
src/legal_agent_harness/calibration.py
src/legal_agent_harness/documents.py
src/legal_agent_harness/audit.py
scripts/run_harness.py
examples/cases.jsonl
examples/responses.jsonl
examples/calibration_cases.jsonl
tests/test_harness.py
docs/EXTRACTION-POLICY.md
docs/DATASET-AUDIT.md
tools/pravo_scraper.py
tools/ips_scraper.py
tools/ips_pdf.py
.opencode/skills/legal-agent-calibration-harness/SKILL.md
```

## Формат кейса

Один JSON-объект на строку (JSONL), кодировка UTF-8 (BOM допускается). Пустые строки
и строки, начинающиеся с `#`, пропускаются; повторяющиеся ключи внутри объекта
запрещены, а в сообщениях об ошибках указывается номер строки файла. Обязательные поля:

```json
{
  "case_id": "case-001",
  "source": {
    "authority": "ВОИС",
    "jurisdiction": "RU",
    "doc_type": "statute",
    "identifier": "ГК РФ ст. 1259",
    "coordinate": "п. 1"
  },
  "expected": {
    "norm_id": "GK-RF-1259",
    "predicate": "предоставляет_охрану",
    "subject": "произведения науки",
    "object": "авторское право",
    "effective_from": "2008-01-01",
    "effective_to": null,
    "confidence": 0.9
  }
}
```

`schema` (JSON Schema, Draft 07): `schemas/calibration_case.schema.json`.
Поля `effective_from` / `effective_to` необязательны; `confidence` — число
в диапазоне `[0, 1]`.

## Экспорт поправок в кейсы

Команда принимает JSON-граф, полученный из `extract_graph()`, и создаёт
отдельный кейс для каждой записи `records`:

```bash
python scripts/run_harness.py export-cases out/graph.json --out out/cases.jsonl
python scripts/run_harness.py validate-cases out/cases.jsonl
```

JSONL также выводится в stdout; без `--out` файл не создаётся.
Источник, координата, тип изменения, описание, confidence и имеющиеся даты
переносятся из каждой записи. Порядок сохраняется; несколько поправок к одной
норме получают разные ID. Идентификатор строится из SHA-256 документа и номера
записи, поэтому повторный экспорт того же графа даёт те же кейсы.
Перестановка записей меняет их ID. Пустой `records` даёт пустой JSONL.

Перед записью проверяется весь набор; некорректная запись останавливает экспорт
без перезаписи существующего файла. CLI использует общий `Redactor` для очистки
секретов и email. Схема кейса не меняется: дополнительные поля графа, включая
`nodes`, `edges` и `evidence`, в кейсы не добавляются.

Для работы из Python доступна новая функция:

```python
from legal_agent_harness import build_cases

cases = build_cases(graph)
```

`build_cases()` сохраняет данные графа в памяти; редакция секретов выполняется
при экспорте через CLI. Существующая `validation_app.build_case(graph)` сохраняет
прежнее поведение: первая запись и случайный ID. Миграция для её пользователей
не требуется.

Экспортированные кейсы — черновики. Автоматически извлечённый `expected` нужно
проверить по источнику перед использованием как эталона. Совпадение при replay
по-прежнему сохраняет `needs_expert_approval=true`.

## Формат ответа агента

Адаптер возвращает JSON-объект с полем `expected` (и опциональным `status`):

```json
{"status": "ok", "expected": { "norm_id": "...", "...": "..." }}
```

Сравнение с ожиданием кейса — точное по всем полям `expected`.

Агент получает только задание `{"case_id": "...", "source": {...}}`
(`build_agent_task`); эталон `expected` ни одному адаптеру не передаётся.
Адаптер `local-process` пишет задание в stdin в кодировке UTF-8.
Повторяющиеся ключи в JSON из stdout отклоняются на любом уровне вложенности:
ответ с двумя `predicate` не может получить автоматическое совпадение.

## Установка и запуск

```bash
pip install -e ".[test]"
```

Без установки:

```bash
python scripts/run_harness.py validate-cases examples/cases.jsonl
python scripts/run_harness.py replay \
  --cases examples/cases.jsonl --responses examples/responses.jsonl
python scripts/run_harness.py run \
  --cases examples/cases.jsonl --command "python my_agent.py" \
  --timeout 10 --max-output-bytes 200000
python scripts/run_harness.py report out.json
```

Для точечной проверки поправки в `run` и `replay` укажите `--case-id`:

```bash
python scripts/run_harness.py replay \
  --cases examples/amendments.jsonl \
  --responses examples/amendments_responses.jsonl \
  --case-id amend-147fz-2017-001
```

Параметр можно повторить для нескольких ID. Кейсы идут в порядке исходного
файла; повтор одного ID не создаёт повторный прогон. Неизвестный ID останавливает
команду до запуска агента. Без параметра выполняется весь набор. Файл кейсов
валидируется целиком, а ответы replay нужны только для выбранных кейсов.
Выбор кейсов не снимает обязательную экспертную проверку.

### Сравнение двух прогонов

Сохраните результаты `run` или `replay` через `--out` до и после изменения
агента. Для сравнения используйте одну версию эталонов с одинаковыми ID.

```bash
python scripts/run_harness.py compare-runs before.json after.json
```

Команда сопоставляет записи по `case_id` независимо от порядка. Например,
если в обоих прогонах совпали два ответа из трёх, итоговый счёт может скрыть
регрессию. Сравнение покажет, где именно поменялся результат.

```text
Совпадения на общих кейсах: 2/3 → 2/3
Регрессии (1)
  case-002
Улучшения (1)
  case-001
Добавлены (0)
Отсутствуют во втором прогоне (0)
```

Регрессия означает переход `approved` из `true` в `false`, улучшение — обратный
переход. Новые и отсутствующие кейсы выводятся отдельно и не меняют счёт.
Если общих ID нет, сравнение завершается ошибкой. Каждый отчёт должен содержать
уникальные непустые строковые `case_id` и логические значения `approved`.
Команда сравнивает только автоматические совпадения. Проверка экспертом
остаётся обязательной.

В CI добавьте `--fail-on-regression`, чтобы любая регрессия вернула код `3`,
даже если общее число совпадений выросло.

### Коды возврата CLI

| Код | Значение |
|-----|----------|
| `0` | успех |
| `1` | ошибка (валидация/адаптер/файл) |
| `2` | ошибка аргументов командной строки |
| `3` | найдена регрессия при `compare-runs --fail-on-regression` |

## Результат прогона

`run`/`replay` печатают JSON-массив результатов. Каждый результат:

- `case_id`, `status` (`approved` | `needs_expert_approval`);
- `rounds` — фактическое число раундов;
- `approved` — автоматическое совпадение (не экспертное одобрение);
- `needs_expert_approval` — всегда `true`;
- `events` — очищенные от секретов события прогона.

## Проверка структуры графа

При извлечении нескольких поправок к одной статье `extract_graph()` создаёт
один узел этой статьи, сохраняя все записи поправок и связи. Узлы идут в порядке
первого появления.

```bash
python scripts/run_harness.py validate-graph out/graph.json
```

Команда проверяет массивы `nodes` и `edges`, непустые строковые ID, уникальность
`nodes[].id` и наличие узлов для каждой ссылки `edges[].from` и `edges[].to`.
Повторные связи и циклы разрешены. Входной файл не изменяется.
При ошибке код возврата — `1`, сообщение указывает запись и поле, например
`nodes[2].id` или `edges[1].to`; индексы начинаются с нуля.

В Python доступна `validate_graph(graph)` из `legal_agent_harness`. Она возвращает
тот же граф или вызывает `GraphValidationError`. Это проверка ID и ссылок,
а не полная проверка JSON Schema или юридической достоверности. Проверка
содержания поправок экспертом остаётся обязательной.

## Политика извлечения и размеченные калибровки

`docs/EXTRACTION-POLICY.md` — рабочая политика агента, собранная по 228 записям
`amendment` и 9 экспертным сессиям датасета
`lawful-good-project/legal-agent-calibrations` (снимок 2026-11-29). Она
фиксирует координату нормы, выбор predicate, даты, доказательство и типовые
ошибки. Сводные цифры — `docs/CALIBRATION-FINDINGS.md`.

Кейсы из размеченных записей импортируются офлайн:

```bash
python scripts/run_harness.py import-calibrations records.jsonl \
  --out examples/calibration_cases.jsonl \
  --sessions calibrations \
  --insights docs/CALIBRATION-FINDINGS.md \
  --snapshot-date 2026-11-29
python scripts/run_harness.py validate-cases examples/calibration_cases.jsonl
python scripts/run_harness.py audit-calibrations records.jsonl \
  --report docs/DATASET-AUDIT.md --json out/audit.json
```

Импорт переносит только юридически значимые поля; `review`, `provenance` и
`figures` в кейс не попадают. Кейсы остаются черновиками. Аудит проверяет
`norm_id`, `article`, `amending_doc`, даты, цитаты и дубликаты; отчёт
`docs/DATASET-AUDIT.md` — очередь на экспертную проверку.

## Поиск и скачивание актов

Сеть использует только инструмент `tools/pravo_scraper.py` (портал
публикаций и IPS); `tools/ips_scraper.py` — реализация IPS-режима и
отдельный CLI для него. Сам harness остаётся офлайн.

```bash
# Поиск по названию и дате акта, только метаданные
python tools/pravo_scraper.py \
  --query "Гражданский кодекс" \
  --document-date-from 2020-01-01 --document-date-to 2024-12-31 \
  --metadata-only --output out/search-gk

# Период публикации и виды акта: название из /api/DocumentTypes или GUID
python tools/pravo_scraper.py \
  --published-from 2022-12-01 --published-to 2022-12-31 \
  --document-types "Федеральный закон,Указ" \
  --max-pages 6 --page-size 200 --limit 1200 --output out/pravo-2022-12

# Конкретный акт по номеру публикации
python tools/pravo_scraper.py \
  --eo-number 0001202212050001 --output out/act
```

`--output` — новый пустой каталог. Инструмент пишет `manifest.json`,
`documents/*.json` и, если PDF не отключён, `pdf/*.pdf`.

Статус `completed` и код выхода `0` означают, что выборка просмотрена
полностью. Если выдача обрезана `--max-pages`/`--page-size`/`--limit`,
статус — `partial`, код выхода — `3`, а `manifest.json["listing"]`
показывает, сколько документов из найденных порталом обработано. Явных
`--eo-number` не может быть больше `--limit`: без `--limit` он
увеличивается до их числа, при меньшем `--limit` — ошибка.

Кодексы и акты до ноября 2011 года на портале публикаций отсутствуют; их
консолидированные редакции берутся из IPS по номеру `nd` через тот же
`pravo_scraper.py`:

```bash
python tools/pravo_scraper.py --nd 102110716 --output out/ips_gk4 --pdf
python tools/pravo_scraper.py --nd 102110716 --all-editions --output out/ips_gk4_all
python tools/pravo_scraper.py \
  --url "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102033239" \
  --output out/ips_gk1
python tools/pravo_dataset.py --from-scraper out/ips_gk4_all --out out/ips_dataset
```

Реестр редакций включает и записи «не готова»; `--include-not-ready`
добавляет их в выборку. `--from-html` принимает сохранённые HTML и MHTML
(cp1251). Режимы портала публикаций и IPS в одном запуске не смешиваются.
Подробности — в `docs/IPS-SCRAPER.md`.

## Датасет «норма → изменение» из pravo.gov.ru и локальных файлов

`tools/pravo_dataset.py` собирает датасет той же схемы, что обучающий набор
`lawful-good-project/norm-change-ru-full`, но из официальных публикаций или
локальных документов:

```bash
# из выгрузки скрапера (карточки + тексты + кандидаты в поправки)
python tools/pravo_dataset.py --from-scraper out/act --out out/dataset

# сразу с портала, с текстовым слоем PDF
python tools/pravo_dataset.py --eo-number 0001202212050001 \
  --download-pdf --pdftotext pdftotext --out out/dataset_live

# локальный корпус: PDF, TXT, HTML, DOCX, RTF
python tools/pravo_dataset.py --local C:\\corpus --out out/dataset_local

# самопроверка на встроенных образцах
python tools/pravo_dataset.py --self-test
```

Запись — одна норма (статья/пункт): снимок на дату публикации, метка «изменена
в течение 12 месяцев», тип изменения, срок, отрасль права, регион и уровень.
Подробности, флаги и ограничения — в `docs/PRAVO-DATASET.md`.

## Локальный корпус

Уже скачанные документы обрабатываются без повторной загрузки:

```bash
# Каталог и все субдиректории
python scripts/run_harness.py extract-documents \
  --paths C:\corpus\laws --out out/corpus --cases out/corpus_cases.jsonl

# Несколько каталогов и отдельный файл
python scripts/run_harness.py extract-documents \
  --paths C:\corpus\gk C:\corpus\fz D:\acts\147-fz.pdf \
  --out out/mixed --cases out/mixed_cases.jsonl

# Только верхний уровень
python scripts/run_harness.py extract-documents \
  --paths C:\corpus\laws --no-recursive
```

Поддерживаются PDF, TXT, MD, CSV, XML, HTML, DOCX и RTF; скрытые каталоги
пропускаются. PDF с текстовым слоем обрабатывается через `pypdf`, если он
установлен; OCR не выполняется. Черновые графы и кейсы требуют проверки
эксперта.

## Тесты

```bash
python -m pytest -q tests/test_harness.py
```

Тесты не используют сеть.

## Форматирование кода

Автоформатирование через [ruff](https://docs.astral.sh/ruff/) — только для
разработки, в runtime-зависимости не входит. Настройки — `[tool.ruff]`
в `pyproject.toml`.

```bash
pip install -e ".[dev]"
python scripts/format_code.py            # отформатировать src, scripts, tests
python scripts/format_code.py --check    # только проверить
python scripts/format_code.py --diff     # показать изменения
python scripts/format_code.py src/legal_agent_harness/core.py   # отдельные файлы
```

## Калибровка изменений в НПА

Для задачи курса `visualcomments/ip-law-course` используйте
`examples/amendments.jsonl`. Кейс описывает официальный источник, координату,
дату вступления в силу и ожидаемое изменение статьи НПА. Поддерживаются
предикаты `изменена`, `дополнена`, `введена`, `изложена_в_новой_редакции`,
`признана_утратившей_силу`, `исключена`, `уточнена`.

```bash
python scripts/run_harness.py validate-cases examples/amendments.jsonl
```

Harness проверяет базовую хронологию: дата действия результата не может быть
раньше даты источника, а `effective_to` не может быть раньше `effective_from`.
Если одна из дат указана только до месяца или года, сравниваются только месяц
или год: `2017-10` не раньше `2017-10-01`, а `2017-09` раньше. Несуществующие
даты вроде `2017-02-30` не проходят валидацию кейса.
Это техническая проверка согласованности, не юридическое заключение. Любое
совпадение всё равно требует явного одобрения эксперта.

## Пошаговая инструкция эксперту

Полная инструкция для эксперта находится в [`docs/EXPERT_VALIDATION_TUTORIAL.md`](docs/EXPERT_VALIDATION_TUTORIAL.md). В ней описано:

- где находится OpenCode skill и исходный код конвейера;
- как открыть проект в OpenCode;
- какой промпт вставить в чат, чтобы агент сам запустил конвейер;
- как запустить локальную форму и открыть её в браузере;
- куда вводить HF API token, не отправляя его в чат;
- как загрузить PDF/TXT/HTML/DOCX/RTF;
- как проверить поля извлечения и направленный граф «изменяющий акт → изменённая норма»;
- как выставить оценку 0–10 и добавить комментарий;
- где сохраняется локальный журнал и как выполняется публикация в Hugging Face;
- как завершить работу, не добавив документы или секреты в Git.

Быстрый запуск:

```powershell
cd C:\путь\к\legal-agent-harness
opencode .
# вставьте промпт из docs/EXPERT_VALIDATION_TUTORIAL.md
```

## Целевые репозитории

- Hugging Face (цель публикации набора): **`lawful-good-project/legal-agent-calibrations`**
- Курс: **`visualcomments/ip-law-course`**

## Ограничения и этика

- Harness не выносит правовых решений: он калибрует извлечение.
- Любой финал требует проверки человеком-экспертом.
- Агент подключается только через явный локальный процесс или replay;
  сетевого доступа harness не предоставляет.
