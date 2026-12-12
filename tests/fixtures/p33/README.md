# P33 — поля amendment-ответа (Андрей Вязовцев)

Задание: не потерять описание изменения (`change_description`) и временные
границы (`effective_from`, `effective_to`). Поля проверены в схеме
`schemas/calibration_case.schema.json` и в валидаторе
`validate_case`/`validate_response`; поведение зафиксировано фикстурами
и тестами `tests/test_p33_amendment_fields.py`. Код рантайма не менялся:
контракт уже реализован точными наборами полей, тесты его закрепляют.
Учебная проверка извлечения, не юридическая консультация.

## Фикстуры

| Файл | Что это | Ожидается |
|---|---|---|
| `valid_full_amendment.jsonl` | полный amendment-кейс: обязательные поля плюс `effective_from`, `effective_to` (дата, а не `null` — проверяются обе временные границы), `change_description`, `confidence` | принят ✅ |
| `extra_field.jsonl` | тот же кейс с лишним полем `expected.effective_form` (типичная опечатка) | отклонён ✅ |
| `generic_minimal.jsonl` | generic-кейс (`doc_type=statute`) только с обязательными полями: без amendment-полей и без `source.effective_date` | принят ✅ |

## Что фиксируют фикстуры и тесты

1. Полный amendment-кейс проходит и `validate_case`, и JSON Schema.
2. Лишнее поле в `expected` (или в `source`) отклоняется **до** запуска
   агента, а ошибка называет поле. Опечатка вроде `effective_form` не
   должна молча отбрасываться: иначе ответ без даты мог бы стать
   `approved` с потерянной временной границей.
3. Generic-кейс принимается без amendment-полей: они не обязательны для
   `doc_type != amending_act` и не должны требоваться «без причины».
4. Потеря `change_description` или любой временной границы в ответе агента —
   расхождение поля: `approved=false`, `needs_expert_approval=true`
   (экспертный gate сохраняется).

## Воспроизведение

```bash
python -m pytest -q tests/test_p33_amendment_fields.py

python scripts/run_harness.py validate-cases tests/fixtures/p33/valid_full_amendment.jsonl
python scripts/run_harness.py validate-cases tests/fixtures/p33/generic_minimal.jsonl
# команда ниже должна завершиться с кодом 1 и назвать поле effective_form:
python scripts/run_harness.py validate-cases tests/fixtures/p33/extra_field.jsonl
```
