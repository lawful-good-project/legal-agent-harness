"""Аудит записей калибровок и нормализация импорта. Сеть не используется."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from legal_agent_harness import (  # noqa: E402
    audit_record,
    audit_records,
    normalize_record,
    render_audit_report,
    render_date_review,
)


def _record(**overrides):
    record = {
        "schema": 1,
        "record_id": "demo-amd-1",
        "profile": "amendment",
        "title_ru": "Пункт 5.1 статьи 1252 ГК РФ",
        "norm": {
            "source_law": "гк-рф",
            "article": "ст.1252/п.5_1",
            "clause": None,
            "norm_id": "гк-рф/ст.1252/п.5_1",
        },
        "amending_doc": "Федеральный закон от 01.07.2017 № 147-ФЗ",
        "predicate": "введена",
        "ts": "2017-07-12",
        "granularity": "day",
        "change_ru": "Введён обязательный претензионный порядок.",
        "figures": [],
        "before_ru": None,
        "after_ru": None,
        "source": {
            "file": "ГК РФ часть IV.txt",
            "coord": "ст. 1 п. 1",
            "doc_type": "npa",
            "license": "official-document",
            "url": None,
        },
        "provenance": {"extracted_by": "demo"},
        "review": {"status": "proposed", "note_ru": None},
        "confidence": 0.9,
        "evidence_quote": "статью 1252 дополнить пунктом 5_1",
    }
    record.update(overrides)
    return record


def test_valid_record_has_no_errors():
    issues = audit_record(_record())
    assert not [issue for issue in issues if issue["severity"] == "error"]


def test_missing_article_is_an_error():
    record = _record()
    record["norm"]["article"] = ""
    codes = {issue["code"] for issue in audit_record(record)}
    assert "article" in codes


def test_bad_norm_id_is_an_error():
    record = _record()
    record["norm"]["norm_id"] = "ст.1252/п.5"
    codes = {issue["code"] for issue in audit_record(record)}
    assert "norm_id_pattern" in codes


def test_placeholder_amending_doc_is_a_warning():
    record = _record(amending_doc="Статья 1")
    issues = audit_record(record)
    assert any(issue["code"] == "amending_doc_placeholder" for issue in issues)
    assert not [issue for issue in issues if issue["severity"] == "error"]


def test_amended_law_in_amending_doc_is_a_warning():
    record = _record(amending_doc="Кодекс Российской Федерации об административных правонарушениях")
    issues = audit_record(record)
    assert any(issue["code"] == "amending_doc_amended_law" for issue in issues)


def test_missing_date_with_date_in_evidence_is_a_warning():
    record = _record(ts=None, evidence_quote="Пункт действует с 1 января 2008 года.")
    issues = audit_record(record)
    assert any(issue["code"] == "date_missing_in_evidence" for issue in issues)


def test_audit_reports_duplicate_record_id():
    report = audit_records([_record(), _record()])
    assert report["error_count"] >= 1
    assert any(issue["code"] == "duplicate_record_id" for issue in report["errors"])


def test_audit_reports_semantic_duplicate():
    first = _record(record_id="a")
    second = _record(record_id="b")
    report = audit_records([first, second])
    assert any(issue["code"] == "duplicate_semantic" for issue in report["warnings"])


def test_render_audit_report_contains_counts():
    report = audit_records([_record()])
    markdown = render_audit_report(report, "records.jsonl")
    assert "records.jsonl" in markdown
    assert "записей: 1" in markdown
    assert "## Распределение замечаний" in markdown


def test_date_review_lists_all_candidates_without_changing_records():
    records = [
        _record(record_id=f"candidate-{i}", ts=None, evidence_quote="01.01.2008")
        for i in range(12)
    ]
    records.append(_record(record_id="has-date", ts="2008-01-01", evidence_quote="01.01.2008"))
    records.append(_record(record_id="no-date", ts=None, evidence_quote="no date"))
    markdown = render_date_review(records)
    assert all(f"candidate-{i}" in markdown for i in range(12))
    assert "2008-01-01" in markdown
    assert "has-date" not in markdown
    assert "no-date" not in markdown
    assert "01.01.2008" not in markdown
    assert all(record["ts"] is None for record in records[:12])


def test_date_review_redacts_and_escapes_values():
    record = _record(record_id="case|one", ts=None, amending_doc="contact@example.com",
                     evidence_quote="01.02.2020")
    markdown = render_date_review([record])
    assert "case\\|one" in markdown
    assert "contact@example.com" not in markdown


def test_date_review_cli_writes_report_and_protects_input(tmp_path):
    records = [
        _record(record_id="example-1", ts=None, evidence_quote="01.02.2020"),
        _record(record_id="example-2", ts=None, evidence_quote="no date"),
    ]
    source = tmp_path / "records.jsonl"
    source.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records), encoding="utf-8")
    output = tmp_path / "report.md"
    command = [sys.executable, str(ROOT / "scripts" / "run_harness.py"),
               "audit-calibrations", str(source), "--date-review"]
    result = subprocess.run(command + [str(output)], capture_output=True)
    assert result.returncode == 0
    text = output.read_text(encoding="utf-8")
    assert "example-1" in text
    assert "example-2" not in text
    assert "2020-02-01" in text
    original = source.read_bytes()
    result = subprocess.run(command + [str(source)], capture_output=True)
    assert result.returncode != 0
    assert source.read_bytes() == original


def test_normalize_record_fixes_prefix_article_and_source_law():
    record = _record()
    record["norm"] = {
        "source_law": "149-фз",
        "article": "",
        "clause": None,
        "norm_id": "ст.10/ч.2",
    }
    normalized = normalize_record(record)
    assert normalized["norm"]["norm_id"] == "фз-149/ст.10/ч.2"
    assert normalized["norm"]["article"] == "ст.10/ч.2"
    assert normalized["norm"]["source_law"] == "фз-149"
    assert record["norm"]["norm_id"] == "ст.10/ч.2"  # исходная запись не меняется


def test_normalize_record_canonicalizes_reversed_clause():
    record = _record()
    record["norm"] = {
        "source_law": "фз-98-о-коммерческой-тайне",
        "article": "ч.1-ст.1",
        "clause": None,
        "norm_id": "фз-98-о-коммерческой-тайне/ч.1-ст.1",
    }
    normalized = normalize_record(record)
    assert normalized["norm"]["norm_id"] == "фз-98-о-коммерческой-тайне/ст.1/ч.1"


def test_invalid_ts_is_reported_without_grouping_duplicates():
    records = [_record(record_id=key, ts=[]) for key in ("a", "b")]
    report = audit_records(records)
    assert report["by_code"]["ts"] == 2
    assert "duplicate_semantic" not in report["by_code"]
