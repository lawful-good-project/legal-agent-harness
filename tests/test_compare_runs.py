"""Сравнение прогонов по case_id без повторного запуска агента."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _cli(*args):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_harness.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _report(path, *pairs):
    rows = [{"case_id": key, "approved": ok} for key, ok in pairs]
    path.write_text(json.dumps(rows), encoding="utf-8-sig")
    return path


def test_equal_totals_can_hide_a_regression(tmp_path):
    examples = ROOT / "examples"
    original = (examples / "responses.jsonl").read_text(encoding="utf-8").splitlines()
    reports = []
    for index in (0, 1):
        rows = [json.loads(line) for line in original]
        rows[index]["response"]["expected"]["norm_id"] = "другая-норма"
        answers = tmp_path / "answers.jsonl"
        answers.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        report = tmp_path / f"run-{index}.json"
        replay = _cli(
            "replay",
            "--cases",
            examples / "cases.jsonl",
            "--responses",
            answers,
            "--out",
            report,
        )
        assert replay.returncode == 0, replay.stderr
        reports.append(report)

    result = _cli("compare-runs", *reports)
    assert result.returncode == 0, result.stderr
    assert "2/3 → 2/3" in result.stdout
    assert "Регрессии (1)\n  case-002" in result.stdout
    assert "Улучшения (1)\n  case-001" in result.stdout
    assert "другая-норма" not in result.stdout
    assert _cli("compare-runs", *reports, "--fail-on-regression").returncode == 3


def test_compare_by_id_separates_coverage_from_quality(tmp_path):
    before = _report(tmp_path / "a", ("a", True), ("b", False), ("old", True))
    after = _report(tmp_path / "b", ("new", False), ("b", False), ("a", True))
    result = _cli("compare-runs", before, after, "--fail-on-regression")
    assert result.returncode == 0, result.stderr
    assert "1/2 → 1/2" in result.stdout
    assert "Регрессии (0)" in result.stdout
    assert "Улучшения (0)" in result.stdout
    assert "Добавлены (1)\n  new" in result.stdout
    assert "Отсутствуют во втором прогоне (1)\n  old" in result.stdout


@pytest.mark.parametrize(
    "data, message",
    [
        ("{", "JSON"),
        ("{}", "массив"),
        ("[null]", "объект"),
        ('[{"case_id":" ","approved":true}]', "case_id"),
        ('[{"case_id":"a"}]', "approved"),
        ('[{"case_id":"a","approved":"false"}]', "approved"),
        ('[{"case_id":"a","approved":1}]', "approved"),
        ('[{"case_id":"a","approved":true,"approved":false}]', "ключ"),
        (
            '[{"case_id":"a","approved":true},{"case_id":"a","approved":false}]',
            "case_id",
        ),
    ],
)
def test_invalid_report_fails_before_printing(tmp_path, data, message):
    before = _report(tmp_path / "a", ("a", True))
    after = tmp_path / "b"
    after.write_text(data, encoding="utf-8")
    result = _cli("compare-runs", before, after)
    assert result.returncode == 1
    assert message in result.stderr
    assert "Traceback" not in result.stderr
    assert not result.stdout


def test_no_common_cases_is_not_a_successful_comparison(tmp_path):
    before = _report(tmp_path / "a", ("a", True))
    after = _report(tmp_path / "b", ("b", True))
    result = _cli("compare-runs", before, after)
    assert result.returncode == 1
    assert "нет общих" in result.stderr


def test_compare_hides_sensitive_ids(tmp_path):
    key = "someone@example.org"
    before = _report(tmp_path / "a", (key, True))
    after = _report(tmp_path / "b", (key, False))
    result = _cli("compare-runs", before, after)
    assert result.returncode == 0
    assert "Регрессии (1)" in result.stdout
    assert key not in result.stdout + result.stderr


def test_net_improvement_still_fails_on_regression(tmp_path):
    before = _report(tmp_path / "a", ("z", False), ("a", False), ("b", True))
    after = _report(tmp_path / "b", ("a", True), ("b", False), ("z", True))
    result = _cli("compare-runs", before, after, "--fail-on-regression")
    assert result.returncode == 3
    assert "1/3 → 2/3" in result.stdout
    assert "Улучшения (2)\n  a\n  z" in result.stdout
