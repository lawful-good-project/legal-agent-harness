"""Модульные тесты harness. Сеть не используется."""

from __future__ import annotations

import json
import os
import shlex
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from legal_agent_harness import (  # noqa: E402
    CaseValidationError,
    HarnessError,
    Redactor,
    ResponseValidationError,
    build_agent_task,
    load_cases,
    load_responses,
    redact,
    run_case,
    validate_case,
    validate_response,
    validate_temporal_consistency,
)
from legal_agent_harness.adapters import (  # noqa: E402
    AdapterError,
    LocalProcessAdapter,
    ReplayAdapter,
    get_adapter,
)
from legal_agent_harness.core import _validate_event_order  # noqa: E402

EXAMPLES = os.path.join(ROOT, "examples")
FIELD_COMPARISON_CASES = os.path.join(EXAMPLES, "field_comparison_cases.jsonl")
FIELD_COMPARISON_RESPONSES = os.path.join(EXAMPLES, "field_comparison_responses.jsonl")
FIELD_COMPARISON_MISMATCHES = {
    "field-comparison-article": "norm_id",
    "field-comparison-predicate": "predicate",
    "field-comparison-object": "object",
    "field-comparison-date": "effective_from",
}


def _case():
    return {
        "case_id": "case-001",
        "source": {
            "authority": "ВОИС",
            "jurisdiction": "RU",
            "doc_type": "statute",
            "identifier": "ГК РФ ст. 1259",
            "coordinate": "п. 1",
        },
        "expected": {
            "norm_id": "GK-RF-1259",
            "predicate": "предоставляет_охрану",
            "subject": "произведения науки",
            "object": "авторское право",
            "effective_from": "2008-01-01",
            "effective_to": None,
            "confidence": 0.9,
        },
    }


def _amendment_case():
    case = _case()
    case["case_id"] = "amendment-001"
    case["source"].update(
        {
            "doc_type": "amending_act",
            "identifier": "ФЗ от 01.07.2017 № 147-ФЗ",
            "effective_date": "2017-10-01",
        }
    )
    case["expected"].update(
        {
            "norm_id": "гк-рф/ст.1252",
            "predicate": "изменена",
            "subject": "ГК РФ ст. 1252",
            "object": "ФЗ-147 от 01.07.2017",
            "effective_from": "2017-10-01",
            "change_description": "Статья изменена федеральным законом.",
        }
    )
    return case


class _CountingAdapter:
    """Адаптер, который отдаёт ответы по очереди и считает вызовы."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    def respond(self, case):
        self.calls += 1
        idx = min(self.calls - 1, len(self._responses) - 1)
        return self._responses[idx]


def test_success_first_round():
    case = _case()
    adapter = ReplayAdapter({"case-001": {"response": {"expected": case["expected"]}}})
    result = run_case(case, adapter)
    assert result.approved is True
    assert result.status == "approved"
    assert result.rounds == 1
    assert [e["event"] for e in result.events] == [
        "task",
        "agent_answer",
        "validator_feedback",
        "expert_review",
        "final",
    ]


def test_failure_after_max_rounds():
    case = _case()
    wrong = dict(case["expected"])
    wrong["norm_id"] = "WRONG"
    adapter = ReplayAdapter({"case-001": {"response": {"expected": wrong}}})
    result = run_case(case, adapter, max_rounds=3)
    assert result.approved is False
    assert result.status == "needs_expert_approval"
    assert result.rounds == 3
    assert sum(1 for e in result.events if e["event"] == "agent_answer") == 3
    assert result.needs_expert_approval is True


def test_final_always_needs_expert_approval():
    case = _case()
    adapter = ReplayAdapter({"case-001": {"response": {"expected": case["expected"]}}})
    result = run_case(case, adapter)
    final = [e for e in result.events if e["event"] == "final"][0]
    assert final["payload"]["needs_expert_approval"] is True
    assert result.needs_expert_approval is True


@pytest.mark.parametrize(
    "tail",
    [
        ("validator_feedback", "final"),
        ("expert_review", "validator_feedback", "final"),
    ],
)
def test_event_order_rejects_missing_or_misplaced_expert_review(tail):
    with pytest.raises(HarnessError, match="порядок событий"):
        _validate_event_order(("task", "agent_answer", *tail))


@pytest.mark.parametrize(
    "claim",
    [
        {"status": "approved"},
        {"approved": True},
        {"expert_approved": True},
        {"needs_expert_approval": False},
        {"expected": {"expert_approved": True}},
    ],
)
def test_agent_cannot_approve_its_own_answer(claim):
    case = _case()
    response = {"expected": dict(case["expected"])}
    if "expected" in claim:
        response["expected"].update(claim["expected"])
    else:
        response.update(claim)
    adapter = ReplayAdapter({"case-001": {"response": response}})

    result = run_case(case, adapter, max_rounds=1)

    assert result.approved is False
    assert result.status == "needs_expert_approval"
    assert result.needs_expert_approval is True
    assert result.events[2]["payload"]["ok"] is False
    assert result.events[-2]["event"] == "expert_review"
    assert result.events[-1]["payload"]["needs_expert_approval"] is True
    assert result.events[-1]["payload"]["response"] is None
    assert result.output == {}


def test_redaction_of_tokens_and_emails():
    payload = {
        "api_key": "test-secret-value",
        "note": "пишите на expert@example.com",
        "header": "Authorization: test-secret-value",
    }
    cleaned = redact(payload)
    assert cleaned["api_key"] == "[REDACTED]"
    assert "expert@example.com" not in json.dumps(cleaned, ensure_ascii=False)
    assert "[REDACTED]" in cleaned["note"]


def test_events_have_no_secrets():
    case = _case()
    case["source"]["identifier"] = (
        "secret expert@example.com token=abcdef0123456789abcdef0123456789"
    )
    adapter = ReplayAdapter({"case-001": {"response": {"expected": case["expected"]}}})
    result = run_case(case, adapter, redactor=Redactor())
    blob = json.dumps(result.events, ensure_ascii=False)
    assert "expert@example.com" not in blob
    assert "abcdef0123456789abcdef0123456789" not in blob


def _leaky_response(case):
    return {
        "expected": dict(case["expected"]),
        "api_key": "test-secret-value",
        "note": "пишите на expert@example.com",
    }


def test_output_has_no_secrets():
    case = _case()
    adapter = ReplayAdapter({"case-001": {"response": _leaky_response(case)}})
    result = run_case(case, adapter)
    assert result.approved is True
    blob = json.dumps(result.to_dict(), ensure_ascii=False)
    assert "test-secret-value" not in blob
    assert "expert@example.com" not in blob
    assert result.output["api_key"] == "[REDACTED]"
    assert result.output["expected"] == case["expected"]


def test_cli_out_and_stdout_have_no_secrets(tmp_path):
    case = _case()
    cases = tmp_path / "cases.jsonl"
    cases.write_text(json.dumps(case, ensure_ascii=False) + "\n", encoding="utf-8")
    responses = tmp_path / "responses.jsonl"
    responses.write_text(
        json.dumps({"case_id": "case-001", "response": _leaky_response(case)}) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "run.json"
    proc = _run_cli(
        ["replay", "--cases", str(cases), "--responses", str(responses), "--out", str(out)]
    )
    assert proc.returncode == 0
    for text in (proc.stdout, out.read_text(encoding="utf-8")):
        assert "test-secret-value" not in text
        assert "expert@example.com" not in text


def test_validate_case_rejects_missing_source_field():
    case = _case()
    del case["source"]["coordinate"]
    with pytest.raises(CaseValidationError):
        validate_case(case)


def test_validate_case_rejects_extra_expected_field():
    case = _case()
    case["expected"]["extra"] = "x"
    with pytest.raises(CaseValidationError):
        validate_case(case)


def test_amendment_case_accepts_effective_date_and_description():
    case = _amendment_case()
    assert validate_case(case) == case


def test_temporal_consistency_rejects_inverted_dates():
    case = _amendment_case()
    response = {"expected": dict(case["expected"], effective_to="2017-01-01")}
    errors = validate_temporal_consistency(case, response)
    assert errors
    assert "effective_to" in errors[0]


def test_temporal_consistency_rejects_date_before_source():
    case = _amendment_case()
    response = {"expected": dict(case["expected"], effective_from="2017-09-30")}
    errors = validate_temporal_consistency(case, response)
    assert errors
    assert "раньше даты источника" in errors[0]


def test_run_case_rejects_change_ended_before_source():
    # Ответ агента с effective_to раньше даты источника не может быть одобрен
    # автоматически: изменение не могло завершиться до вступления акта в силу.
    case = _amendment_case()
    answer = {
        "status": "ok",
        "expected": dict(case["expected"], effective_to="2017-09-30"),
    }
    result = run_case(case, ReplayAdapter({case["case_id"]: {"response": answer}}))
    assert result.approved is False
    assert result.needs_expert_approval is True
    feedback = [e for e in result.events if e["event"] == "validator_feedback"][-1]
    assert "завершилось до вступления акта в силу" in feedback["payload"]["reason"]


def test_run_case_accepts_change_end_at_month_precision():
    # effective_to «2017-10» не раньше даты источника «2017-10-01»: день
    # окончания внутри октября неизвестен, противоречия нет.
    case = _amendment_case()
    case["expected"]["effective_to"] = "2017-10"
    answer = {"status": "ok", "expected": dict(case["expected"])}
    result = run_case(case, ReplayAdapter({case["case_id"]: {"response": answer}}))
    assert result.approved is True
    assert result.rounds == 1


def test_run_case_accepts_missing_change_end():
    # Отсутствие effective_to не считается ошибкой.
    case = _amendment_case()
    answer = {"status": "ok", "expected": dict(case["expected"], effective_to=None)}
    result = run_case(case, ReplayAdapter({case["case_id"]: {"response": answer}}))
    assert result.approved is True
    assert result.rounds == 1


def test_amendment_predicate_must_be_canonical():
    case = _amendment_case()
    case["expected"]["predicate"] = "упомянута"
    with pytest.raises(CaseValidationError, match="predicate"):
        validate_case(case)


def test_effective_date_format_is_checked():
    case = _amendment_case()
    case["source"]["effective_date"] = "не дата"
    with pytest.raises(CaseValidationError, match="effective_date"):
        validate_case(case)


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("confidence", "0.9", "confidence должен быть числом"),
        ("confidence", True, "confidence должен быть числом"),
        ("confidence", float("nan"), r"confidence должен быть в диапазоне"),
        ("norm_id", 1252, "непустыми строками"),
        ("subject", ["ГК РФ ст. 1252"], "непустыми строками"),
        ("object", "   ", "непустыми строками"),
        ("effective_from", "вчера", "effective_from имеет неверный формат"),
        ("effective_from", "01.10.2017", "effective_from имеет неверный формат"),
        ("effective_to", 2018, "effective_to имеет неверный формат"),
        ("change_description", 42, "change_description"),
        ("change_description", "х" * 2001, "change_description"),
    ],
)
def test_validate_case_rejects_wrong_expected_types(field, value, message):
    case = _amendment_case()
    case["expected"][field] = value
    with pytest.raises(CaseValidationError, match=message):
        validate_case(case)


@pytest.mark.parametrize(
    "field, value",
    [
        ("confidence", 1),
        ("confidence", 0.0),
        ("effective_from", "2017"),
        ("effective_from", "2017-10"),
        ("effective_to", None),
        ("change_description", None),
        ("change_description", "х" * 2000),
    ],
)
def test_validate_case_accepts_valid_expected_values(field, value):
    case = _amendment_case()
    case["expected"][field] = value
    assert validate_case(case) == case


@pytest.mark.parametrize("case_factory", [_case, _amendment_case])
@pytest.mark.parametrize("field", ["effective_from", "effective_to"])
@pytest.mark.parametrize("value", [2018, True, [], {}, "01.01.2018", ""])
def test_validate_response_rejects_malformed_dates(case_factory, field, value):
    response = {"expected": dict(case_factory()["expected"], **{field: value})}
    with pytest.raises(ResponseValidationError, match=f"expected: поле {field}"):
        validate_response(response)


@pytest.mark.parametrize("field", ["effective_from", "effective_to"])
@pytest.mark.parametrize("value", [None, "2018", "2018-01", "2018-01-01"])
def test_validate_response_accepts_supported_dates(field, value):
    response = {"expected": dict(_case()["expected"], **{field: value})}
    assert validate_response(response) is response


def test_validate_response_accepts_omitted_dates():
    expected = dict(_case()["expected"])
    expected.pop("effective_from")
    expected.pop("effective_to")
    response = {"expected": expected}
    assert validate_response(response) is response


@pytest.mark.parametrize(
    "field, value", [("effective_from", 2018), ("effective_to", ["2018-01-01"])]
)
def test_run_case_retries_after_malformed_response_date(field, value):
    case = _amendment_case()
    wrong = {"expected": dict(case["expected"], **{field: value})}
    correct = {"expected": dict(case["expected"])}
    adapter = _CountingAdapter([wrong, correct])

    result = run_case(case, adapter, max_rounds=2)

    assert adapter.calls == result.rounds == 2
    assert result.approved is True
    assert result.needs_expert_approval is True
    feedback = [
        event["payload"]
        for event in result.events
        if event["event"] == "validator_feedback"
    ]
    assert feedback[0]["ok"] is False
    assert f"expected: поле {field}" in feedback[0]["reason"]
    assert feedback[1]["ok"] is True
    assert result.events[-1]["payload"]["needs_expert_approval"] is True


def test_amendment_temporal_error_prevents_approval():
    case = _amendment_case()
    wrong = dict(case["expected"], effective_from="2017-09-30")
    adapter = ReplayAdapter({"amendment-001": {"response": {"expected": wrong}}})
    result = run_case(case, adapter)
    assert result.approved is False
    assert result.status == "needs_expert_approval"


def test_validate_response_accepts_full_amendment_answer():
    response = {"status": "ok", "expected": dict(_amendment_case()["expected"])}
    response["expected"]["effective_to"] = None
    assert validate_response(response) is response


def test_validate_response_rejects_unknown_expected_field():
    # Раньше опечатка effective_form молча отбрасывалась: эталон без дат
    # совпадал, и ответ с потерянной датой получал approved.
    expected = dict(_case()["expected"], effective_form="2017-10-01")
    with pytest.raises(ResponseValidationError, match="effective_form"):
        validate_response({"expected": expected})


@pytest.mark.parametrize("value", [12345, ["описание"], "x" * 2001])
def test_validate_response_rejects_bad_change_description(value):
    expected = dict(_case()["expected"], change_description=value)
    with pytest.raises(ResponseValidationError, match="change_description"):
        validate_response({"expected": expected})


def test_validate_response_rejects_missing_expected():
    with pytest.raises(ResponseValidationError, match="объект expected"):
        validate_response({"status": "ok"})


def test_validate_response_rejects_empty_norm_id():
    expected = dict(_case()["expected"], norm_id="")
    with pytest.raises(
        ResponseValidationError,
        match=r"обязательные поля отсутствуют/пусты: \['norm_id'\]",
    ):
        validate_response({"expected": expected})


def test_validate_response_rejects_missing_confidence():
    expected = dict(_case()["expected"])
    del expected["confidence"]
    with pytest.raises(
        ResponseValidationError,
        match=r"обязательные поля отсутствуют/пусты: \['confidence'\]",
    ):
        validate_response({"expected": expected})


def test_validate_response_rejects_unknown_status():
    response = {
        "status": "unknown",
        "expected": dict(_case()["expected"]),
    }
    with pytest.raises(ResponseValidationError, match="недопустимый status"):
        validate_response(response)


def test_validate_response_accepts_valid_answer():
    response = {
        "status": "ok",
        "expected": dict(_case()["expected"]),
    }
    assert validate_response(response) is response


def test_invalid_status_is_not_approved_even_when_expected_matches():
    case = _case()
    response = {"status": "unknown", "expected": dict(case["expected"])}
    adapter = ReplayAdapter({"case-001": {"response": response}})

    result = run_case(case, adapter, max_rounds=1)

    assert result.approved is False
    assert result.status == "needs_expert_approval"
    feedback = next(
        event["payload"]
        for event in result.events
        if event["event"] == "validator_feedback"
    )
    assert feedback["ok"] is False
    assert "недопустимый status" in feedback["reason"]


def test_unknown_response_field_is_not_approved():
    case = _case()
    wrong = dict(case["expected"], effective_form="2017-10-01")
    adapter = ReplayAdapter({"case-001": {"response": {"expected": wrong}}})
    result = run_case(case, adapter)
    assert result.approved is False
    assert result.status == "needs_expert_approval"
    assert result.needs_expert_approval is True
    feedback = result.events[2]["payload"]
    assert feedback["ok"] is False
    assert "недопустимые поля" in feedback["reason"]


def test_replay_adapter_returns_supplied_json():
    case = _case()
    payload = {"expected": dict(case["expected"])}
    adapter = ReplayAdapter({"case-001": {"response": payload}})
    assert adapter.respond(case) == payload


def test_replay_adapter_missing_case():
    with pytest.raises(AdapterError):
        ReplayAdapter({}).respond(_case())


def test_get_adapter_local_process_requires_command():
    with pytest.raises(AdapterError):
        get_adapter("local-process")


def _python_agent(code, **kwargs):
    kwargs.setdefault("timeout", 10)
    return LocalProcessAdapter([sys.executable, "-c", code], **kwargs)


@pytest.mark.parametrize("limit", [0, True, 1.5, "2"])
def test_run_case_rejects_invalid_round_limit(limit):
    adapter = _CountingAdapter([])
    with pytest.raises(HarnessError, match="max_rounds"):
        run_case(_case(), adapter, max_rounds=limit)
    assert adapter.calls == 0


def test_run_case_does_not_pass_expected_to_adapter():
    case = _amendment_case()
    seen = []

    class _SpyAdapter:
        def respond(self, task):
            seen.append(task)
            return {"expected": case["expected"]}

    result = run_case(case, _SpyAdapter())
    assert seen == [build_agent_task(case)]
    assert sorted(seen[0]) == ["case_id", "source"]
    assert "expected" not in result.events[0]["payload"]


def test_agent_task_is_deep_copied_before_adapter():
    case = _amendment_case()

    class _MutatingAdapter:
        def respond(self, task):
            task["source"]["identifier"] = "подменено"
            return {"expected": case["expected"]}

    result = run_case(case, _MutatingAdapter(), max_rounds=1)
    assert case["source"]["identifier"] == "ФЗ от 01.07.2017 № 147-ФЗ"
    assert result.events[0]["payload"]["source"]["identifier"] == "ФЗ от 01.07.2017 № 147-ФЗ"


def test_local_process_echo_agent_is_not_approved():
    case = _amendment_case()
    adapter = _python_agent(
        "import sys\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
    )
    result = run_case(case, adapter, max_rounds=1)
    assert result.approved is False


def test_local_process_agent_answer_is_approved():
    case = _amendment_case()
    answer = json.dumps({"expected": case["expected"]}, ensure_ascii=True)
    adapter = _python_agent(
        "import json, sys\n"
        "task = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n"
        "assert task['source']['identifier'] == 'ФЗ от 01.07.2017 № 147-ФЗ'\n"
        f"print({answer!r})\n"
    )
    result = run_case(case, adapter)
    assert result.approved is True
    assert result.rounds == 1


def test_local_process_returns_json_object():
    adapter = _python_agent("print('{\"status\": \"ok\", \"expected\": {}}')")
    assert adapter.respond({}) == {"status": "ok", "expected": {}}


def test_local_process_timeout():
    adapter = _python_agent("import time; time.sleep(30)", timeout=0.5)
    started = time.monotonic()
    with pytest.raises(AdapterError, match="таймаут"):
        adapter.respond({})
    assert time.monotonic() - started < 5


def test_local_process_output_at_limit_is_accepted():
    adapter = _python_agent(
        "import sys; sys.stdout.write('{}' + ' ' * 98)", max_output_bytes=100
    )
    assert adapter.respond({}) == {}


def test_local_process_output_over_limit():
    adapter = _python_agent(
        "import sys; sys.stdout.write('{}' + ' ' * 99)", max_output_bytes=100
    )
    with pytest.raises(AdapterError, match="лимит"):
        adapter.respond({})


def test_local_process_endless_output_is_cut_off():
    # Процесс пишет без конца: лимит должен сработать до таймаута,
    # не накапливая весь вывод в памяти.
    adapter = _python_agent(
        "import sys\n"
        "while True:\n"
        "    sys.stdout.buffer.write(b'x' * 65536)\n",
        max_output_bytes=1000,
        timeout=30,
    )
    started = time.monotonic()
    with pytest.raises(AdapterError, match="лимит"):
        adapter.respond({})
    assert time.monotonic() - started < 10


def test_local_process_nonzero_exit():
    adapter = _python_agent("import sys; sys.stderr.write('boom'); sys.exit(3)")
    with pytest.raises(AdapterError, match="кодом 3: boom"):
        adapter.respond({})


@pytest.mark.parametrize(
    "stdout, message",
    [
        ("", "пустой stdout"),
        ("not json", "некорректный JSON"),
        ("[1, 2]", "JSON-объект"),
    ],
)
def test_local_process_invalid_stdout(stdout, message):
    adapter = _python_agent(f"import sys; sys.stdout.write({stdout!r})")
    with pytest.raises(AdapterError, match=message):
        adapter.respond({})


def test_local_process_child_holding_stdout_does_not_hang():
    adapter = _python_agent(
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'])\n"
        "print('{}')\n",
        timeout=30,
    )
    started = time.monotonic()
    with pytest.raises(AdapterError, match="не был закрыт"):
        adapter.respond({})
    assert time.monotonic() - started < 4


def test_local_process_missing_executable():
    adapter = LocalProcessAdapter(["legal-agent-harness-no-such-binary"])
    with pytest.raises(AdapterError, match="не найден"):
        adapter.respond({})


def test_local_process_shell_string_command():
    if os.name == "nt":
        command = "echo {}"
    else:
        command = "printf '{}'"
    adapter = LocalProcessAdapter(command, use_shell=True)
    assert adapter.respond({}) == {}


def test_local_process_rejects_nonfinite_limits():
    with pytest.raises(AdapterError):
        LocalProcessAdapter([sys.executable], timeout=float("inf"))
    with pytest.raises(AdapterError):
        LocalProcessAdapter([sys.executable], timeout=float("nan"))
    with pytest.raises(AdapterError):
        LocalProcessAdapter([sys.executable], max_output_bytes=float("nan"))


def test_local_process_string_command_does_not_use_shell():
    code = "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))"
    if os.name == "nt":
        adapter = LocalProcessAdapter(
            [sys.executable, "-c", code, ";", "echo", "hacked"]
        )
    else:
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} ; echo hacked"
        adapter = get_adapter("local-process", command=command)
    assert adapter.respond({}) == {"argv": [";", "echo", "hacked"]}


def test_local_process_failure_is_reported_not_raised():
    case = _amendment_case()
    adapter = _python_agent("import sys; sys.exit(1)")
    result = run_case(case, adapter, max_rounds=2)
    assert result.approved is False
    assert result.rounds == 2
    feedback = [e for e in result.events if e["event"] == "validator_feedback"]
    assert all("ошибка адаптера" in e["payload"]["reason"] for e in feedback)


def test_examples_load_and_pass():
    cases = load_cases(os.path.join(EXAMPLES, "cases.jsonl"))
    responses = load_responses(os.path.join(EXAMPLES, "responses.jsonl"))
    assert len(cases) == 3
    adapter = ReplayAdapter(responses)
    for case in cases:
        result = run_case(case, adapter)
        assert result.approved is True
        assert result.needs_expert_approval is True


@pytest.mark.parametrize("case_id, field", FIELD_COMPARISON_MISMATCHES.items())
def test_field_comparison_reports_single_mismatched_field(case_id, field):
    case = {item["case_id"]: item for item in load_cases(FIELD_COMPARISON_CASES)}[case_id]
    responses = load_responses(FIELD_COMPARISON_RESPONSES)
    adapter = ReplayAdapter(responses)

    result = run_case(case, adapter, max_rounds=1)

    assert result.approved is False
    assert result.needs_expert_approval is True
    feedback = next(
        event["payload"]
        for event in result.events
        if event["event"] == "validator_feedback"
    )
    assert feedback["ok"] is False
    assert feedback["mismatched_fields"] == [field]
    assert feedback["reason"] == f"Расхождения в полях {field}"
    assert feedback["mismatched_values"] == {
        field: {
            "expected": case["expected"][field],
            "actual": responses[case_id]["response"]["expected"][field],
        }
    }


def test_field_comparison_mismatched_values_are_redacted_and_show_missing_fields():
    case = _amendment_case()
    case["expected"]["object"] = "expert@example.com"
    response = {"expected": dict(case["expected"], object="agent@example.com")}
    del response["expected"]["change_description"]
    adapter = ReplayAdapter({case["case_id"]: {"response": response}})

    result = run_case(case, adapter, max_rounds=1)

    feedback = next(
        event["payload"]
        for event in result.events
        if event["event"] == "validator_feedback"
    )
    assert feedback["mismatched_values"] == {
        "object": {"expected": "[REDACTED]", "actual": "[REDACTED]"},
        "change_description": {"expected": case["expected"]["change_description"]},
    }


def _run_cli(args):
    import subprocess

    return subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "run_harness.py"), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
        check=False,
    )


def test_cli_help():
    proc = _run_cli(["--help"])
    assert proc.returncode == 0
    assert "validate-cases" in proc.stdout
    assert "replay" in proc.stdout


def test_cli_validate_cases_exit_status():
    proc = _run_cli(["validate-cases", os.path.join("examples", "cases.jsonl")])
    assert proc.returncode == 0
    assert "3" in proc.stdout


def test_cli_replay_exit_status():
    proc = _run_cli(
        [
            "replay",
            "--cases",
            os.path.join("examples", "cases.jsonl"),
            "--responses",
            os.path.join("examples", "responses.jsonl"),
        ]
    )
    assert proc.returncode == 0
    assert "needs_expert_approval" in proc.stdout


@pytest.mark.parametrize(
    "field, value", [("effective_from", 2018), ("effective_to", ["2018-01-01"])]
)
def test_cli_replay_handles_malformed_response_dates(tmp_path, field, value):
    case = _amendment_case()
    cases = tmp_path / "cases.jsonl"
    cases.write_text(json.dumps(case) + "\n", encoding="utf-8")
    responses = tmp_path / "responses.jsonl"
    response = {"expected": dict(case["expected"], **{field: value})}
    responses.write_text(
        json.dumps({"case_id": case["case_id"], "response": response}) + "\n",
        encoding="utf-8",
    )

    proc = _run_cli(
        [
            "replay",
            "--cases",
            str(cases),
            "--responses",
            str(responses),
            "--max-rounds",
            "2",
        ]
    )

    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr
    (result,) = json.loads(proc.stdout)
    assert result["approved"] is False
    assert result["status"] == "needs_expert_approval"
    assert result["needs_expert_approval"] is True
    assert result["rounds"] == 2
    feedback = [
        event["payload"]
        for event in result["events"]
        if event["event"] == "validator_feedback"
    ]
    assert len(feedback) == 2
    assert all(not item["ok"] for item in feedback)
    assert all(f"expected: поле {field}" in item["reason"] for item in feedback)


@pytest.fixture
def report_input(tmp_path):
    results = [
        {
            "case_id": "matched",
            "status": "approved",
            "rounds": 1,
            "approved": True,
            "needs_expert_approval": True,
            "events": [],
            "output": {},
        },
        {
            "case_id": "unmatched",
            "status": "needs_expert_approval",
            "rounds": 3,
            "approved": False,
            "needs_expert_approval": True,
            "events": [],
            "output": {},
        },
    ]
    path = tmp_path / "report.json"
    path.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    return path


def test_cli_report_values_and_format(report_input):
    proc = _run_cli(["report", str(report_input)])
    assert proc.returncode == 0
    assert proc.stderr == ""
    assert proc.stdout == (
        "Отчёт о калибровке\n"
        "  кейсов:              2\n"
        "  совпало:             1\n"
        "  ждут эксперта:       2\n"
        "  среднее число раундов: 2.00\n"
        "  OK matched status=approved rounds=1\n"
        "  !! unmatched status=needs_expert_approval rounds=3\n"
    )


def test_cli_report_shows_field_comparison_mismatched_fields_and_values(tmp_path):
    report_path = tmp_path / "run.json"
    replay = _run_cli(
        [
            "replay",
            "--cases",
            FIELD_COMPARISON_CASES,
            "--responses",
            FIELD_COMPARISON_RESPONSES,
            "--max-rounds",
            "1",
            "--out",
            str(report_path),
        ]
    )
    assert replay.returncode == 0, replay.stderr

    report = _run_cli(["report", str(report_path)])
    assert report.returncode == 0, report.stderr
    cases = {case["case_id"]: case["expected"] for case in load_cases(FIELD_COMPARISON_CASES)}
    responses = load_responses(FIELD_COMPARISON_RESPONSES)
    for case_id, field in FIELD_COMPARISON_MISMATCHES.items():
        expected = cases[case_id][field]
        actual = responses[case_id]["response"]["expected"][field]
        assert (
            f"  !! {case_id} status=needs_expert_approval rounds=1\n"
            f"     Расхождения в полях {field}\n"
            f'       {field} — ожидалось "{expected}", получено "{actual}"\n'
        ) in report.stdout


def test_cli_no_command_returns_error():
    proc = _run_cli([])
    assert proc.returncode == 1


def test_amendment_nan_confidence_prevents_approval():
    fixture = os.path.join(ROOT, "tests", "fixtures", "llm_nan_response.json")
    with open(fixture, encoding="utf-8") as fh:
        recorded_confidence = json.load(fh)["expected"]["confidence"]
    case = _amendment_case()
    for confidence in (recorded_confidence, "NaN"):
        response = {"expected": dict(case["expected"], confidence=confidence)}
        adapter = ReplayAdapter({case["case_id"]: {"response": response}})
        result = run_case(case, adapter)
        assert result.approved is False, confidence


@pytest.mark.parametrize("confidence", ["0.9", " 0.9 ", True, [0.9]])
def test_non_numeric_confidence_never_matches(confidence):
    case = _amendment_case()
    if confidence is True:
        case["expected"]["confidence"] = 1
    response = {"expected": dict(case["expected"], confidence=confidence)}
    adapter = ReplayAdapter({case["case_id"]: {"response": response}})
    result = run_case(case, adapter)
    assert result.approved is False
    assert result.status == "needs_expert_approval"
    assert result.needs_expert_approval is True


def test_huge_integer_confidence_does_not_crash_run():
    case = _amendment_case()
    # Так json.loads разбирает число из 401 цифры: int, а не float.
    response = {"expected": dict(case["expected"], confidence=10**400)}
    adapter = ReplayAdapter({case["case_id"]: {"response": response}})
    result = run_case(case, adapter)
    assert result.approved is False
    assert result.status == "needs_expert_approval"


def test_confidence_comparison_preserves_tolerance():
    case = _amendment_case()
    for confidence, approved in [(0.9 + 5e-10, True), (0.9 + 2e-9, False)]:
        response = {"expected": dict(case["expected"], confidence=confidence)}
        adapter = ReplayAdapter({case["case_id"]: {"response": response}})
        result = run_case(case, adapter)
        assert result.approved is approved, confidence


def _assert_cli_error(proc, message):
    assert proc.returncode == 1
    assert message in proc.stderr
    assert "Traceback" not in proc.stderr


def test_cli_validate_cases_missing_file(tmp_path):
    proc = _run_cli(["validate-cases", str(tmp_path / "missing.jsonl")])
    _assert_cli_error(proc, "ОШИБКА работы с файлом")


def test_cli_replay_missing_responses(tmp_path):
    proc = _run_cli(
        [
            "replay",
            "--cases",
            os.path.join("examples", "cases.jsonl"),
            "--responses",
            str(tmp_path / "missing.jsonl"),
        ]
    )
    _assert_cli_error(proc, "ОШИБКА работы с файлом")


def test_cli_replay_out_to_missing_directory(tmp_path):
    proc = _run_cli(
        [
            "replay",
            "--cases",
            os.path.join("examples", "cases.jsonl"),
            "--responses",
            os.path.join("examples", "responses.jsonl"),
            "--out",
            str(tmp_path / "no-such-dir" / "run.json"),
        ]
    )
    _assert_cli_error(proc, "ОШИБКА работы с файлом")


@pytest.mark.parametrize(
    "report, message",
    [
        ([1, 2], "JSON-объектами"),
        ([{"case_id": "x", "rounds": "3"}], "rounds"),
    ],
)
def test_cli_report_rejects_malformed_results(tmp_path, report, message):
    path = tmp_path / "run.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    proc = _run_cli(["report", str(path)])
    _assert_cli_error(proc, message)
