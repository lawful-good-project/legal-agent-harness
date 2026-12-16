"""P33: поля amendment-ответа — описание и временные границы.

Фикстуры и описание ожидаемого поведения: tests/fixtures/p33/README.md.
Код рантайма не меняется: тесты закрепляют контракт валидации кейсов
с amendment-полями и поведение прогона, когда ответ теряет
change_description или временные границы изменения.
"""

from __future__ import annotations

import copy
import json
import os
import sys

import pytest
from jsonschema import Draft7Validator, ValidationError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from legal_agent_harness import (  # noqa: E402
    CaseValidationError,
    load_cases,
    run_case,
    validate_case,
)
from legal_agent_harness.adapters import ReplayAdapter  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "p33")

# Поля amendment-профиля, которые нельзя потерять в ответе.
AMENDMENT_FIELDS = ("effective_from", "effective_to", "change_description")
REQUIRED_EXPECTED_FIELDS = {"norm_id", "predicate", "subject", "object", "confidence"}


def _fixture(name: str) -> str:
    return os.path.join(FIXTURES, name + ".jsonl")


def _raw_fixture(name: str):
    with open(_fixture(name), encoding="utf-8") as stream:
        return json.loads(stream.read())


@pytest.fixture(scope="module")
def case_schema():
    with open(
        os.path.join(ROOT, "schemas", "calibration_case.schema.json"), encoding="utf-8"
    ) as stream:
        schema = json.load(stream)
    Draft7Validator.check_schema(schema)
    return Draft7Validator(schema)


@pytest.fixture(scope="module")
def full_case():
    (case,) = load_cases(_fixture("valid_full_amendment"))
    return case


def test_full_amendment_case_accepted(full_case, case_schema):
    """Полный amendment-кейс принимается валидатором и схемой."""
    assert validate_case(full_case) is full_case
    case_schema.validate(full_case)
    expected = full_case["expected"]
    for field in (*AMENDMENT_FIELDS, "confidence"):
        assert field in expected, field
    assert isinstance(expected["change_description"], str)
    assert expected["change_description"].strip() != ""
    assert expected["effective_from"] == "2024-07-01"
    assert expected["effective_to"] == "2025-07-01"
    assert isinstance(expected["confidence"], float)
    assert 0.0 <= expected["confidence"] <= 1.0


def test_full_amendment_case_replays_without_losing_fields(full_case):
    """Совпавший ответ получает approved, но экспертный gate сохраняется,
    а описание и временные границы не теряются в output."""
    adapter = ReplayAdapter(
        {full_case["case_id"]: {"response": {"expected": dict(full_case["expected"])}}}
    )
    result = run_case(full_case, adapter, max_rounds=1)
    assert result.approved is True
    assert result.needs_expert_approval is True
    for field in (*AMENDMENT_FIELDS, "confidence"):
        assert result.output["expected"][field] == full_case["expected"][field], field


def test_extra_expected_field_rejected(case_schema):
    """Кейс с лишним полем effective_form отклоняется до запуска агента,
    ошибка называет поле; схема отклоняет его так же."""
    with pytest.raises(CaseValidationError, match="effective_form") as exc_info:
        load_cases(_fixture("extra_field"))
    assert "недопустимые поля" in str(exc_info.value)
    with pytest.raises(ValidationError):
        case_schema.validate(_raw_fixture("extra_field"))


def test_extra_source_field_rejected(full_case):
    case = copy.deepcopy(full_case)
    case["source"]["note"] = "лишнее поле"
    with pytest.raises(CaseValidationError, match="недопустимые поля"):
        validate_case(case)


def test_generic_case_without_amendment_fields_accepted(case_schema):
    """Generic-кейс не требует amendment-полей: принимается только
    с обязательными полями expected и без source.effective_date."""
    (case,) = load_cases(_fixture("generic_minimal"))
    assert validate_case(case) is case
    case_schema.validate(case)
    assert set(case["expected"]) == REQUIRED_EXPECTED_FIELDS
    assert "effective_date" not in case["source"]


@pytest.mark.parametrize("field", AMENDMENT_FIELDS)
def test_answer_losing_amendment_field_is_not_approved(full_case, field):
    """Потеря описания или временной границы в ответе не даёт approved:
    результат остаётся за экспертом."""
    expected = dict(full_case["expected"])
    del expected[field]
    adapter = ReplayAdapter({full_case["case_id"]: {"response": {"expected": expected}}})
    result = run_case(full_case, adapter, max_rounds=1)
    assert result.approved is False
    assert result.status == "needs_expert_approval"
    assert result.needs_expert_approval is True
    feedback = next(
        event["payload"]
        for event in result.events
        if event["event"] == "validator_feedback"
    )
    assert feedback["ok"] is False
    assert feedback["mismatched_fields"] == [field]
