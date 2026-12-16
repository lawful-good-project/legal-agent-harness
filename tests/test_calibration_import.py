"""Импорт размеченных калибровок в кейсы harness. Сеть не используется."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from legal_agent_harness import (  # noqa: E402
    CalibrationError,
    cases_from_records,
    load_cases,
    record_to_case,
    render_insights,
)


def _record(**overrides):
    record = {
        "schema": 1,
        "record_id": "demo-amd-1",
        "profile": "amendment",
        "title_ru": "Пункт 5.1 статьи 1252 ГК РФ введён",
        "norm": {
            "source_law": "ГК РФ",
            "article": "ст.1252",
            "clause": "п.5_1",
            "norm_id": "гк-рф/ст.1252/п.5_1",
        },
        "amending_doc": "Федеральный закон от 01.07.2017 № 147-ФЗ",
        "predicate": "введена",
        "ts": "2017-07-12",
        "granularity": "day",
        "change_ru": "Пункт 5_1 вводит обязательный претензионный порядок.",
        "source": {
            "file": "law__ГК_РФ.txt",
            "coord": "ст. 1 п. 1",
            "doc_type": "npa",
            "license": "official-document",
        },
        "review": {"status": "proposed"},
        "confidence": 0.9,
        "evidence_quote": "статью 1252 дополнить пунктом 5_1",
    }
    record.update(overrides)
    return record


def test_record_to_case_carries_legal_fields():
    case = record_to_case(_record())
    assert case["case_id"] == "demo-amd-1"
    assert case["source"] == {
        "authority": "Государственная Дума ФС РФ",
        "jurisdiction": "RU",
        "doc_type": "amending_act",
        "identifier": "Федеральный закон от 01.07.2017 № 147-ФЗ",
        "coordinate": "ст. 1 п. 1",
        "effective_date": "2017-07-12",
    }
    assert case["expected"]["norm_id"] == "гк-рф/ст.1252/п.5_1"
    assert case["expected"]["predicate"] == "введена"
    assert case["expected"]["subject"] == "гк-рф ст.1252 п.5_1"
    assert case["expected"]["object"].startswith("Федеральный закон")
    assert case["expected"]["effective_from"] == "2017-07-12"
    assert case["expected"]["effective_to"] is None
    assert case["expected"]["confidence"] == 0.9


def test_record_to_case_rejects_unknown_predicate():
    with pytest.raises(CalibrationError, match="predicate"):
        record_to_case(_record(predicate="переписана"))


def test_record_to_case_rejects_missing_coordinate():
    record = _record()
    record["source"]["coord"] = ""
    with pytest.raises(CalibrationError, match="source.coord"):
        record_to_case(record)


def test_cases_from_records_skips_other_profiles():
    cases = cases_from_records([_record(), {"record_id": "x", "profile": "experiment"}])
    assert [case["case_id"] for case in cases] == ["demo-amd-1"]


def test_committed_calibration_cases_are_valid():
    path = ROOT / "examples" / "calibration_cases.jsonl"
    cases = load_cases(str(path))
    assert len(cases) == 228
    by_id = {case["case_id"]: case for case in cases}
    assert by_id["8mvr3-amd-2"]["expected"]["predicate"] == "изложена_в_новой_редакции"
    assert by_id["chikishev_id-amd-2"]["expected"]["effective_from"] == "2014-10-01"
    assert all(case["expected"]["confidence"] <= 1 for case in cases)


def test_render_insights_contains_counts():
    markdown = render_insights([_record()], snapshot_date="2026-11-29")
    assert "2026-11-29" in markdown
    assert "введена" in markdown
    assert "ГК РФ" in markdown


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_import_rejects_nonfinite_confidence(value):
    with pytest.raises(CalibrationError, match="confidence"):
        record_to_case(_record(confidence=value))
