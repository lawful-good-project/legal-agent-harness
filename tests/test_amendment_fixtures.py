"""Проверка пар кейс–ответ для поправок к ГК РФ."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from legal_agent_harness import (
    ReplayAdapter,
    load_cases,
    load_responses,
    run_case,
)


def test_amendment_fixtures_replay():
    examples = ROOT / "examples"
    cases = load_cases(str(examples / "amendments.jsonl"))
    responses = load_responses(str(examples / "amendments_responses.jsonl"))
    assert {case["case_id"] for case in cases} == responses.keys()

    by_id = {case["case_id"]: case for case in cases}
    changes = {
        "amend-introduce-001": ("гк-рф/ст.1253.1", "введена", "2013-08-01"),
        "amend-rewrite-001": ("гк-рф/ст.1363", "изложена_в_новой_редакции", "2015-01-01"),
        "amend-exclude-001": ("гк-рф/ст.1431/п.2", "исключена", "2014-10-01"),
    }
    for case_id, change in changes.items():
        expected = by_id[case_id]["expected"]
        assert (expected["norm_id"], expected["predicate"], expected["effective_from"]) == change

    assert by_id["amend-rewrite-001"]["source"]["effective_date"] == "2014-10-01"
    exclusion = by_id["amend-exclude-001"]
    assert exclusion["source"]["coordinate"] == "ст. 3 п. 130 подп. «б»"
    assert "предложение второе" in exclusion["expected"]["subject"]

    adapter = ReplayAdapter(responses)
    for case in cases:
        result = run_case(case, adapter)
        assert result.approved is True, case["case_id"]
        assert result.needs_expert_approval is True, case["case_id"]
