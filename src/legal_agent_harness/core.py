"""Ядро harness: валидация кейсов, событий, повторов и редакция секретов.

Только стандартная библиотека. Сеть не используется.
"""

from __future__ import annotations

import copy
import datetime
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

# События прогона. Порядок отражает жизненный цикл кейса.
EVENTS = (
    "task",
    "agent_answer",
    "validator_feedback",
    "expert_review",
    "final",
)

_EVENT_TRANSITIONS = {
    None: ("task",),
    "task": ("agent_answer",),
    "agent_answer": ("validator_feedback",),
    "validator_feedback": ("agent_answer", "expert_review"),
    "expert_review": ("final",),
    "final": (),
}

# Финальный вердикт всегда требует одобрения эксперта.
FINAL_ALWAYS_NEEDS_EXPERT_APPROVAL = True

_APPROVAL_FIELDS = ("approved", "expert_approved", "needs_expert_approval")

DEFAULT_MAX_ROUNDS = 3

# Обязательные поля источника.
SOURCE_REQUIRED_FIELDS = (
    "authority",
    "jurisdiction",
    "doc_type",
    "identifier",
    "coordinate",
)

AMENDMENT_PREDICATES = frozenset(
    {
        "изменена",
        "дополнена",
        "введена",
        "изложена_в_новой_редакции",
        "признана_утратившей_силу",
        "исключена",
        "уточнена",
    }
)

# Обязательные поля ожидания.
EXPECTED_REQUIRED_FIELDS = (
    "norm_id",
    "predicate",
    "subject",
    "object",
    "confidence",
)

# Допустимые границы (exact keys) для source/expected.
SOURCE_ALLOWED_FIELDS = frozenset(SOURCE_REQUIRED_FIELDS + ("effective_date",))
EXPECTED_ALLOWED_FIELDS = frozenset(
    EXPECTED_REQUIRED_FIELDS + ("effective_from", "effective_to", "change_description")
)

# Обязательные поля expected, которые должны быть непустыми строками.
EXPECTED_STRING_FIELDS = ("norm_id", "predicate", "subject", "object")

CHANGE_DESCRIPTION_MAX_LENGTH = 2000

# Дата в source/expected: ГГГГ, ГГГГ-ММ или ГГГГ-ММ-ДД.
_DATE_RE = re.compile(r"[0-9]{4}(-[0-9]{2}(-[0-9]{2})?)?")

# Поля кейса, которые видит агент. Эталон expected агенту не передаётся.
AGENT_TASK_FIELDS = ("case_id", "source")

# Секреты: ключи, которые должны быть вырезаны из событий.
_SECRET_KEY_RE = re.compile(
    r"(token|secret|api[_-]?key|password|passwd|credential|authorization|bearer)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Кандидат в номер телефона: цифры с пробелами, дефисами, точками и скобками,
# необязательный «+» в начале. Решение принимает _redact_phone.
_PHONE_CANDIDATE_RE = re.compile(
    r"(?<![\w+\-/])(?:\+[ \t ]?)?\(?\d[\d()\-. \t ]*\d(?!\w)"
)
# Дата внутри кандидата: «01.07.2017 147-ФЗ» — это реквизиты акта, а не телефон.
_DATE_IN_TEXT_RE = re.compile(
    r"(?<!\d)(?:\d{1,2}[.\-]\d{1,2}[.\-]\d{4}|\d{4}[.\-]\d{1,2}[.\-]\d{1,2})(?!\d)"
)
# Длинные токен-подобные строки (>=24 символов); решение принимает _redact_token.
_TOKEN_RE = re.compile(r"\b[A-Za-z0-9_\-\.]{24,}\b")
# Части «читаемого» имени: домена (publication.pravo.gov.ru) или
# snake_case-идентификатора. У случайного токена части длинные или с цифрами.
_TOKEN_SEPARATOR_RE = re.compile(r"[._\-]+")
_READABLE_PART_MAX = 15
# Абсолютные локальные пути (домашние, временные и системные каталоги, диски и
# сетевые ресурсы Windows, ~/): попадают в отчёт из traceback упавшего агента
# и раскрывают имя пользователя или устройство машины.
# Относительные идентификаторы норм вида «гк-рф/ст.1252» и URL не затрагиваются.
_LOCAL_PATH_RE = re.compile(
    r"(?<![\w./:\\])"
    r"(?:/(?:Users|home|root|tmp|private|var|mnt|Volumes|opt|srv|etc|usr|media)"
    r"(?=[/\s\"']|$)"
    r"|~(?=/)|[A-Za-z]:\\|\\\\(?=[^\s\\]))"
    # Знак препинания в конце («run.log,», «run.log)») — часть текста, не пути.
    r"(?:[^\s\"'<>|]*[^\s\"'<>|.,;:!?)\]}])?"
)

REDACTION_PLACEHOLDER = "[REDACTED]"


class HarnessError(Exception):
    """Базовая ошибка harness."""


class CaseValidationError(HarnessError):
    """Кейс не проходит валидацию схемы."""


class ResponseValidationError(HarnessError):
    """Ответ агента не проходит валидацию ожидаемой структуры."""


def _is_str(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _is_optional_date(value: Any) -> bool:
    """None или существующая дата вида ГГГГ, ГГГГ-ММ, ГГГГ-ММ-ДД.

    Шаблон пропускает 2017-13-45 и 2017-02-30, поэтому дата дополнительно
    сверяется с календарём; отсутствующие месяц и день считаются первыми.
    """
    if value is None:
        return True
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        return False
    year, month, day = (value.split("-") + ["01", "01"])[:3]
    try:
        datetime.date(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def _redact_phone(match: "re.Match[str]") -> str:
    """Заменяет кандидата, если это номер телефона любой страны.

    С «+» — международный формат (E.164): от 8 до 15 цифр. Без «+» —
    национальный формат: 10–11 цифр в 3–5 группах
    («8 (900) 000-00-00», «(202) 555-0123», «020 7946 0000»). Если группы
    разделены только пробелами, нужен национальный префикс «8 xxx» или «0…»:
    иначе это перечень статей («125 126 1270»). Сплошные числа (ИНН, ОГРН),
    даты и суммы с разрядами («1 000 000 000») не трогаются.
    """
    text = match.group(0)
    if _DATE_IN_TEXT_RE.search(text):
        return text
    groups = re.findall(r"\d+", text)
    digits = sum(len(g) for g in groups)
    if text.startswith("+"):
        is_phone = 8 <= digits <= 15
    else:
        only_spaces = not re.search(r"[()\-.]", text)
        has_prefix = (groups[0] == "8" and len(groups[1]) == 3) or (
            len(groups[0]) >= 2 and groups[0].startswith("0")
        )
        is_phone = (
            10 <= digits <= 11
            and 3 <= len(groups) <= 5
            and not all(len(g) == 3 for g in groups[1:])
            and (has_prefix or not only_spaces)
        )
    return REDACTION_PLACEHOLDER if is_phone else text


def _redact_token(match: "re.Match[str]") -> str:
    """Заменяет длинную строку, если она похожа на токен.

    Сохраняются только читаемые имена: без цифр, из нескольких коротких частей
    через «.», «-» или «_» (домен publication.pravo.gov.ru, идентификатор
    legal_agent_calibration_case). Строки с цифрами (ключи, хеши, hex-ID)
    и длинные сплошные последовательности букв вырезаются, как и раньше.
    """
    text = match.group(0)
    parts = [part for part in _TOKEN_SEPARATOR_RE.split(text) if part]
    readable = (
        len(parts) > 1
        and not any(ch.isdigit() for ch in text)
        and all(len(part) <= _READABLE_PART_MAX for part in parts)
    )
    return text if readable else REDACTION_PLACEHOLDER


def validate_case(case: Any) -> Dict[str, Any]:
    """Проверяет кейс и возвращает его же.

    Требует точного набора полей source и expected (без пропусков и лишних).
    """
    if not isinstance(case, dict):
        raise CaseValidationError("кейс должен быть JSON-объектом")
    case_id = case.get("case_id")
    if not _is_str(case_id):
        raise CaseValidationError("case_id обязателен и должен быть непустой строкой")

    source = case.get("source")
    if not isinstance(source, dict):
        raise CaseValidationError(
            f"[{case_id}] source обязателен и должен быть объектом"
        )
    missing_src = [f for f in SOURCE_REQUIRED_FIELDS if not _is_str(source.get(f))]
    if missing_src:
        raise CaseValidationError(
            f"[{case_id}] source: обязательные поля отсутствуют/пусты: {missing_src}"
        )
    extra_src = sorted(set(source) - SOURCE_ALLOWED_FIELDS)
    if extra_src:
        raise CaseValidationError(f"[{case_id}] source: недопустимые поля: {extra_src}")

    if "effective_date" in source and not _is_optional_date(source["effective_date"]):
        raise CaseValidationError(
            f"[{case_id}] source.effective_date имеет неверный формат "
            "или такой даты не существует"
        )

    expected = case.get("expected")
    if not isinstance(expected, dict):
        raise CaseValidationError(
            f"[{case_id}] expected обязателен и должен быть объектом"
        )
    missing_exp = [
        f
        for f in EXPECTED_REQUIRED_FIELDS
        if (expected.get(f) is None or expected.get(f) == "")
    ]
    if missing_exp:
        raise CaseValidationError(
            f"[{case_id}] expected: обязательные поля отсутствуют/пусты: {missing_exp}"
        )
    extra_exp = sorted(set(expected) - EXPECTED_ALLOWED_FIELDS)
    if extra_exp:
        raise CaseValidationError(
            f"[{case_id}] expected: недопустимые поля: {extra_exp}"
        )
    not_str = [f for f in EXPECTED_STRING_FIELDS if not _is_str(expected[f])]
    if not_str:
        raise CaseValidationError(
            f"[{case_id}] expected: поля должны быть непустыми строками: {not_str}"
        )
    for f in ("effective_from", "effective_to"):
        if f in expected and not _is_optional_date(expected[f]):
            raise CaseValidationError(
                f"[{case_id}] expected.{f} имеет неверный формат "
                "или такой даты не существует"
            )
    description = expected.get("change_description")
    if description is not None and (
        not isinstance(description, str)
        or len(description) > CHANGE_DESCRIPTION_MAX_LENGTH
    ):
        raise CaseValidationError(
            f"[{case_id}] expected.change_description должен быть строкой "
            f"не длиннее {CHANGE_DESCRIPTION_MAX_LENGTH} символов"
        )
    # Эталон с противоречивыми датами никогда не станет approved в run_case:
    # ответ, совпавший с ним, отклонит validate_temporal_consistency.
    chronology = validate_temporal_consistency(case, case)
    if chronology:
        raise CaseValidationError(
            f"[{case_id}] expected: противоречивая хронология: {'; '.join(chronology)}"
        )

    if source.get("doc_type") == "amending_act":
        predicate = expected.get("predicate")
        if predicate not in AMENDMENT_PREDICATES:
            raise CaseValidationError(
                f"[{case_id}] expected.predicate недопустим для amending_act: {predicate!r}"
            )

    conf = expected.get("confidence")
    # bool — подкласс int в Python, но в JSON true не число.
    if isinstance(conf, bool) or not isinstance(conf, (int, float)):
        raise CaseValidationError(f"[{case_id}] expected.confidence должен быть числом")
    if not 0.0 <= conf <= 1.0:
        raise CaseValidationError(
            f"[{case_id}] expected.confidence должен быть в диапазоне [0, 1]"
        )
    return case


def validate_response(response: Any) -> Dict[str, Any]:
    """Проверяет ответ агента: должен содержать expected-структуру."""
    if not isinstance(response, dict):
        raise ResponseValidationError("ответ должен быть JSON-объектом")
    if "status" in response and response.get("status") not in ("ok", "needs_revision"):
        raise ResponseValidationError(
            f"недопустимый status: {response.get('status')!r}"
        )
    expected = response.get("expected")
    if not isinstance(expected, dict):
        raise ResponseValidationError("ответ должен содержать объект expected")
    approval_fields = [
        name for name in _APPROVAL_FIELDS if name in response or name in expected
    ]
    if approval_fields:
        raise ResponseValidationError(
            f"ответ агента содержит поля одобрения: {', '.join(approval_fields)}"
        )
    missing = [
        f
        for f in EXPECTED_REQUIRED_FIELDS
        if (expected.get(f) is None or expected.get(f) == "")
    ]
    if missing:
        raise ResponseValidationError(
            f"ответ.expected: обязательные поля отсутствуют/пусты: {missing}"
        )
    # Как и в кейсе, набор полей точный: поле с опечаткой (effective_form)
    # иначе молча отбрасывалось, и ответ без даты мог стать approved.
    extra = sorted(set(expected) - EXPECTED_ALLOWED_FIELDS)
    if extra:
        raise ResponseValidationError(
            f"ответ.expected: недопустимые поля: {extra}; "
            f"допустимы только {sorted(EXPECTED_ALLOWED_FIELDS)}"
        )
    for field in ("effective_from", "effective_to"):
        if field in expected and not _is_optional_date(expected[field]):
            raise ResponseValidationError(
                f"ответ.expected: поле {field} имеет неверный формат: "
                "ожидается ГГГГ, ГГГГ-ММ, ГГГГ-ММ-ДД или null"
            )
    description = expected.get("change_description")
    if description is not None and (
        not isinstance(description, str)
        or len(description) > CHANGE_DESCRIPTION_MAX_LENGTH
    ):
        raise ResponseValidationError(
            "ответ.expected: change_description должен быть строкой "
            f"не длиннее {CHANGE_DESCRIPTION_MAX_LENGTH} символов"
        )
    return response


def _mismatched_fields(
    case: Dict[str, Any], response: Dict[str, Any]
) -> List[str]:
    """Возвращает имена полей expected, значения которых различаются."""
    want = case.get("expected", {})
    got = response.get("expected", {})
    fields: List[str] = []
    for key, value in want.items():
        if key == "confidence":
            # Нечисловая уверенность не может совпасть ни с каким эталоном
            # (PR #37): булевы и строки считаем расхождением поля.
            if isinstance(got.get(key), bool) or not isinstance(
                got.get(key), (int, float)
            ):
                fields.append(key)
                continue
            try:
                if not abs(float(value) - float(got.get(key))) <= 1e-9:
                    fields.append(key)
            except (TypeError, ValueError, OverflowError):
                fields.append(key)
        elif got.get(key) != value:
            fields.append(key)
    return fields


def matches_expectation(case: Dict[str, Any], response: Dict[str, Any]) -> bool:
    """Точное сравнение полей expected кейса и ответа агента."""
    return not _mismatched_fields(case, response)


def _is_earlier(date: str, other: str) -> bool:
    """date заведомо раньше other с учётом точности дат.

    Если одна из дат указана только до месяца или года, сравниваются только
    месяц или год: «2017-10» не раньше «2017-10-01» (1 октября входит
    в октябрь), а «2017-09» раньше. Посимвольное сравнение строк считало
    более короткую «2017-10» раньше «2017-10-01».
    """
    precision = min(len(date), len(other))
    return date[:precision] < other[:precision]


def validate_temporal_consistency(
    case: Dict[str, Any], response: Dict[str, Any]
) -> List[str]:
    """Проверяет базовую хронологию изменения нормы.

    Это проверка здравого смысла, а не юридическое заключение: отсутствие даты
    не считается ошибкой, но противоречивые даты не могут быть одобрены.
    Неполная дата (ГГГГ или ГГГГ-ММ) — тоже частично отсутствующая: ошибкой
    считается только противоречие, которое есть при любом дне внутри периода.
    """
    source_date = case.get("source", {}).get("effective_date")
    expected = response.get("expected", {})
    effective_from = expected.get("effective_from")
    effective_to = expected.get("effective_to")
    errors: List[str] = []
    if source_date and effective_from and _is_earlier(effective_from, source_date):
        errors.append(
            f"effective_from {effective_from} раньше даты источника {source_date}"
        )
    if effective_from and effective_to and _is_earlier(effective_to, effective_from):
        errors.append(
            f"effective_to {effective_to} раньше effective_from {effective_from}"
        )
    elif source_date and effective_to and _is_earlier(effective_to, source_date):
        # Начало может отсутствовать или быть указано только с точностью до года.
        errors.append(
            f"effective_to {effective_to} раньше даты источника {source_date}"
        )
    return errors


def _check_change_end_before_source(
    case: Dict[str, Any], response: Dict[str, Any]
) -> List[str]:
    """Изменение не могло завершиться до вступления изменяющего акта в силу.

    В отличие от проверок validate_temporal_consistency, эта применяется
    только к ответу агента в run_case: обратная сила закона встречается,
    поэтому кейс целиком не запрещается, но конфликт не даёт автоматически
    одобрить ответ и отправляет его на экспертную проверку. Отсутствие дат
    не считается ошибкой.
    """
    source_date = case.get("source", {}).get("effective_date")
    effective_to = response.get("expected", {}).get("effective_to")
    if source_date and effective_to and _is_earlier(effective_to, source_date):
        return [
            f"effective_to {effective_to} раньше даты источника {source_date}: "
            "изменение завершилось до вступления акта в силу"
        ]
    return []


def redact(value: Any) -> Any:
    """Рекурсивно вырезает токены/секреты/email/локальные пути из событий."""
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _SECRET_KEY_RE.search(key):
                out[key] = REDACTION_PLACEHOLDER
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        value = _LOCAL_PATH_RE.sub(REDACTION_PLACEHOLDER, value)
        value = _EMAIL_RE.sub(REDACTION_PLACEHOLDER, value)
        value = _TOKEN_RE.sub(_redact_token, value)
        value = _PHONE_CANDIDATE_RE.sub(_redact_phone, value)
        return value
    return value


class Redactor:
    """Настраиваемый редактор секретов для событий прогона."""

    def __init__(self, extra_patterns: Optional[Iterable[str]] = None) -> None:
        self._patterns = [re.compile(p) for p in (extra_patterns or [])]

    def scrub(self, value: Any) -> Any:
        value = redact(value)
        if self._patterns:
            value = _apply_extra(value, self._patterns)
        return value


def _apply_extra(value: Any, patterns: List[re.Pattern]) -> Any:
    if isinstance(value, dict):
        return {k: _apply_extra(v, patterns) for k, v in value.items()}
    if isinstance(value, list):
        return [_apply_extra(v, patterns) for v in value]
    if isinstance(value, str):
        for pattern in patterns:
            value = pattern.sub(REDACTION_PLACEHOLDER, value)
        return value
    return value


@dataclass
class RunEvent:
    """Одно событие прогона кейса."""

    case_id: str
    event: str
    round: int
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self, redactor: Optional[Redactor] = None) -> Dict[str, Any]:
        if self.event not in EVENTS:
            raise HarnessError(f"неизвестный тип события: {self.event!r}")
        data = {
            "case_id": self.case_id,
            "event": self.event,
            "round": self.round,
            "payload": self.payload,
        }
        redactor = redactor or Redactor()
        return redactor.scrub(data)


@dataclass
class RunResult:
    """Результат прогона одного кейса."""

    case_id: str
    status: str
    rounds: int
    approved: bool
    needs_expert_approval: bool
    events: List[Dict[str, Any]] = field(default_factory=list)
    output: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "status": self.status,
            "rounds": self.rounds,
            "approved": self.approved,
            "needs_expert_approval": self.needs_expert_approval,
            "events": self.events,
            "output": self.output,
        }


def build_agent_task(case: Dict[str, Any]) -> Dict[str, Any]:
    """Возвращает задание для агента: только поля AGENT_TASK_FIELDS."""
    return copy.deepcopy({key: case[key] for key in AGENT_TASK_FIELDS})


def _validate_event_order(events: Iterable[str]) -> None:
    previous = None
    for event in events:
        if event not in _EVENT_TRANSITIONS[previous]:
            raise HarnessError(
                f"неверный порядок событий: {event!r} после {previous!r}"
            )
        previous = event
    if previous != "final":
        raise HarnessError("неверный порядок событий: отсутствует final")


def run_case(
    case: Dict[str, Any],
    adapter: Any,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
    redactor: Optional[Redactor] = None,
) -> RunResult:
    """Прогоняет один кейс через адаптер с ограниченным числом повторов.

    Всегда эмитит события task -> agent_answer -> validator_feedback
    -> expert_review -> final. final всегда требует одобрения эксперта.
    """
    validate_case(case)
    if type(max_rounds) is not int or max_rounds < 1:
        raise HarnessError("max_rounds должен быть целым числом от 1")
    redactor = redactor or Redactor()
    case_id = case["case_id"]

    events: List[RunEvent] = []

    def emit(event: str, round_no: int, payload: Dict[str, Any]) -> None:
        events.append(RunEvent(case_id, event, round_no, payload))

    emit("task", 0, build_agent_task(case))

    attempts = 0
    last_response: Optional[Dict[str, Any]] = None
    last_error: Optional[str] = None
    matched = False

    for round_no in range(1, max_rounds + 1):
        attempts = round_no
        try:
            raw = adapter.respond(build_agent_task(case))
        except Exception as exc:  # адаптер обязан изолировать свои ошибки
            last_error = f"ошибка адаптера: {exc}"
            emit("agent_answer", round_no, {"error": last_error})
            emit("validator_feedback", round_no, {"ok": False, "reason": last_error})
            continue

        emit("agent_answer", round_no, {"response": raw})

        try:
            response = validate_response(raw)
        except ResponseValidationError as exc:
            last_error = str(exc)
            emit("validator_feedback", round_no, {"ok": False, "reason": last_error})
            continue

        last_response = response
        mismatched_fields = _mismatched_fields(case, response)
        actual = response["expected"]
        mismatched_values = {}
        for field in mismatched_fields:
            values = {"expected": case["expected"][field]}
            if field in actual:
                values["actual"] = actual[field]
            mismatched_values[field] = values

        reasons = validate_temporal_consistency(case, response)
        reasons += _check_change_end_before_source(case, response)
        if mismatched_fields:
            reasons.append(f"Расхождения в полях {', '.join(mismatched_fields)}")
        matched = not reasons
        emit(
            "validator_feedback",
            round_no,
            {
                "ok": matched,
                "reason": "совпадение" if matched else ". ".join(reasons),
                "mismatched_fields": mismatched_fields,
                "mismatched_values": mismatched_values,
            },
        )
        if matched:
            break

    approved = bool(matched)
    status = "approved" if approved else "needs_expert_approval"
    emit(
        "expert_review",
        0,
        {
            "approved": approved,
            "attempts": attempts,
            "last_error": last_error,
        },
    )
    emit(
        "final",
        0,
        {
            "status": status,
            "needs_expert_approval": FINAL_ALWAYS_NEEDS_EXPERT_APPROVAL,
            "attempts": attempts,
            "response": last_response,
        },
    )
    _validate_event_order(ev.event for ev in events)

    return RunResult(
        case_id=case_id,
        status=status,
        rounds=attempts,
        approved=approved,
        needs_expert_approval=FINAL_ALWAYS_NEEDS_EXPERT_APPROVAL,
        events=[ev.to_dict(redactor) for ev in events],
        # output печатается CLI и пишется в --out, поэтому чистится как события.
        output=redactor.scrub(last_response or {}),
    )


def load_cases(path: str) -> List[Dict[str, Any]]:
    """Загружает и валидирует все кейсы из JSONL-файла.

    ``case_id`` должен быть уникален в пределах файла. Дубликат — ошибка:
    иначе ``replay`` подставит один и тот же ответ в два разных кейса, а в
    отчёте прогона их события невозможно будет различить.
    """
    cases: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for line_no, obj in _iter_jsonl(path):
        try:
            validate_case(obj)
        except CaseValidationError as exc:
            raise CaseValidationError(f"{path}:{line_no}: {exc}") from exc
        case_id = obj["case_id"]
        if case_id in seen:
            raise CaseValidationError(
                f"{path}:{line_no}: дублирующийся case_id {case_id!r} "
                f"(впервые встречается в строке {seen[case_id]})"
            )
        seen[case_id] = line_no
        cases.append(obj)
    return cases


def load_responses(path: str) -> Dict[str, Dict[str, Any]]:
    """Загружает карту case_id -> response из JSONL-файла.

    ``case_id`` должен быть уникален. Раньше второй ответ с тем же ``case_id``
    молча перезаписывал первый, и было неизвестно, какой из ответов агента
    попал в прогон; теперь это ошибка валидации.
    """
    responses: Dict[str, Dict[str, Any]] = {}
    seen: Dict[str, int] = {}
    for line_no, obj in _iter_jsonl(path):
        if not isinstance(obj, dict) or not _is_str(obj.get("case_id")):
            raise ResponseValidationError(f"{path}:{line_no}: требуется case_id")
        case_id = obj["case_id"]
        if case_id in seen:
            raise ResponseValidationError(
                f"{path}:{line_no}: дублирующийся case_id {case_id!r} "
                f"(впервые встречается в строке {seen[case_id]})"
            )
        seen[case_id] = line_no
        responses[case_id] = obj
    return responses


class _DuplicateKeyError(ValueError):
    """Повторяющийся ключ внутри одного JSON-объекта."""


def _reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError(f"повторяющийся ключ {key!r} внутри JSON-объекта")
        obj[key] = value
    return obj


def _iter_jsonl(path: str) -> Iterator[Tuple[int, Any]]:
    """Читает JSONL и возвращает пары (номер строки в файле, объект).

    - UTF-8 BOM в начале файла допускается: так сохраняют файлы некоторые
      редакторы Windows, и раньше такой файл падал с «некорректный JSON».
    - Пустые строки и строки-комментарии (``#``) пропускаются, но номер строки
      остаётся физическим, чтобы сообщение об ошибке указывало на ту строку,
      которую эксперт видит в редакторе.
    - Повторяющийся ключ внутри объекта — ошибка: ``json.loads`` молча оставил
      бы последнее значение, и второе ``"predicate"`` подменило бы первое.
    """
    with open(path, "r", encoding="utf-8-sig") as fh:
        for line_no, line in enumerate(fh, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line, object_pairs_hook=_reject_duplicate_keys)
            except json.JSONDecodeError as exc:
                raise HarnessError(
                    f"{path}:{line_no}: некорректный JSON: {exc}"
                ) from exc
            except _DuplicateKeyError as exc:
                raise HarnessError(f"{path}:{line_no}: {exc}") from exc
            yield line_no, obj
