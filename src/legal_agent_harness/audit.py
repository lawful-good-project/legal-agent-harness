"""Аудит записей калибровочного датасета. Только стандартная библиотека.

Модуль проверяет структурные инварианты записи amendment, ищет дубликаты и
типовые ошибки, которые встретились при интеграции открытых PR:
- неканонический norm_id и расхождение с norm.source_law;
- пустой norm.article;
- amending_doc-заглушка или название изменяемого кодекса;
- отсутствие даты при наличии даты в evidence_quote;
- дублирующиеся record_id и смысловые дубликаты;
- слишком короткая цитата или слишком длинное описание.

Аудит не выносит юридических решений: он только подсвечивает места для
эксперта.
"""

from __future__ import annotations

import datetime
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .core import Redactor

PREDICATES = frozenset(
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

_NORM_ID_RE = re.compile(r"^[a-z0-9а-я-]+/.+$")
_DATE_RE = re.compile(r"^[0-9]{4}(-[0-9]{2}(-[0-9]{2})?)?$")
_MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
_MONTH_RE = "|".join(_MONTHS)
_DATE_IN_TEXT_RE = re.compile(
    rf"(?:(?<!\d)(\d{{1,2}})\s+({_MONTH_RE})\s+(\d{{4}})"
    rf"|(?<!\d)(\d{{2}})\.(\d{{2}})\.(\d{{4}}))",
    re.IGNORECASE,
)
_AMENDED_LAW_RE = re.compile(
    r"(?:^|\s)(?:Кодекс|часть\s+(?:первая|вторая|третья|четвертая|четвёртая)\s+"
    r"(?:Гражданского|ГК)|Гражданский кодекс|ГК РФ)",
    re.IGNORECASE,
)
_ACT_PREFIX_RE = re.compile(
    r"^(?:Федеральн\w*\s+закон|Постановлен\w*|приказ|Указ|Распоряжен\w*)",
    re.IGNORECASE,
)


def _issue(code: str, severity: str, record_id: str, message: str) -> Dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "record_id": record_id,
        "message": message,
    }


def _valid_date(value: Any) -> bool:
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


def _date_from_text(text: str) -> Optional[str]:
    match = _DATE_IN_TEXT_RE.search(text or "")
    if not match:
        return None
    if match.group(1):
        day = int(match.group(1))
        month = _MONTHS.index(match.group(2).lower()) + 1
        year = int(match.group(3))
    else:
        day, month, year = int(match.group(4)), int(match.group(5)), int(match.group(6))
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


def audit_record(record: Any) -> List[Dict[str, str]]:
    """Проверяет одну запись и возвращает список замечаний."""
    if not isinstance(record, dict):
        return [_issue("record_not_object", "error", "?", "запись не JSON-объект")]
    record_id = str(record.get("record_id") or "?")
    issues: List[Dict[str, str]] = []

    def error(code: str, message: str) -> None:
        issues.append(_issue(code, "error", record_id, message))

    def warning(code: str, message: str) -> None:
        issues.append(_issue(code, "warning", record_id, message))

    if record.get("schema") != 1:
        error("schema", "поле schema должно быть равно 1")
    if record.get("profile") != "amendment":
        error("profile", "профиль должен быть amendment")
    if not isinstance(record.get("record_id"), str) or not record["record_id"].strip():
        error("record_id", "record_id обязателен")

    norm = record.get("norm")
    if not isinstance(norm, dict):
        error("norm", "отсутствует объект norm")
        norm = {}
    norm_id = norm.get("norm_id")
    if not isinstance(norm_id, str) or not norm_id.strip():
        error("norm_id", "отсутствует norm.norm_id")
    elif not _NORM_ID_RE.fullmatch(norm_id):
        error("norm_id_pattern", f"norm_id не соответствует схеме: {norm_id!r}")
    source_law = str(norm.get("source_law") or "").strip()
    if not source_law:
        error("source_law", "отсутствует norm.source_law")
    elif isinstance(norm_id, str) and "/" in norm_id and source_law != norm_id.split("/", 1)[0]:
        warning(
            "source_law_prefix",
            f"source_law {source_law!r} не совпадает с префиксом norm_id "
            f"{norm_id.split('/', 1)[0]!r}",
        )
    article = str(norm.get("article") or "").strip()
    if not article:
        error("article", "отсутствует norm.article")

    predicate = record.get("predicate")
    if predicate not in PREDICATES:
        error("predicate", f"недопустимый predicate: {predicate!r}")

    amending_doc = str(record.get("amending_doc") or "").strip()
    if not amending_doc:
        error("amending_doc", "отсутствует amending_doc")
    elif amending_doc in ("Статья 1", "не установлено", "не определён", "не определен"):
        warning("amending_doc_placeholder", "amending_doc содержит заглушку")
    elif not _ACT_PREFIX_RE.match(amending_doc) and _AMENDED_LAW_RE.search(amending_doc):
        warning(
            "amending_doc_amended_law",
            "amending_doc похож на изменяемый кодекс, а не на изменяющий акт",
        )

    change = record.get("change_ru")
    if not isinstance(change, str) or not change.strip():
        error("change_ru", "отсутствует change_ru")
    elif len(change) > 2000:
        error("change_ru_length", "change_ru длиннее 2000 символов")

    evidence = record.get("evidence_quote")
    if not isinstance(evidence, str) or not evidence.strip():
        error("evidence_quote", "отсутствует evidence_quote")
    elif len(evidence.strip()) < 20:
        warning("evidence_short", "evidence_quote короче 20 символов")

    confidence = record.get("confidence")
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0.0 <= float(confidence) <= 1.0
    ):
        error("confidence", "confidence должен быть числом в диапазоне [0, 1]")

    ts = record.get("ts")
    if not _valid_date(ts):
        error("ts", f"ts имеет неверный формат или не существует: {ts!r}")
    elif ts is None and isinstance(evidence, str):
        found = _date_from_text(evidence)
        if found:
            warning(
                "date_missing_in_evidence",
                f"ts не заполнен; в evidence_quote есть дата {found} — "
                "проверьте, это дата действия изменения или дата акта",
            )

    source = record.get("source")
    if not isinstance(source, dict):
        error("source", "отсутствует объект source")
    else:
        for field in ("file", "coord", "doc_type", "license"):
            if not str(source.get(field) or "").strip():
                error(f"source_{field}", f"отсутствует source.{field}")
        coord = str(source.get("coord") or "").strip().casefold()
        if coord in ("не определена", "не определено", "весь документ", "не установлено"):
            warning("source_coord_placeholder", "source.coord содержит заглушку")

    review = record.get("review")
    if not isinstance(review, dict):
        error("review", "отсутствует объект review")
    elif review.get("status") not in ("proposed", "approved", "rejected"):
        warning("review_status", "review.status нестандартный")

    return issues


def _semantic_key(record: Dict[str, Any]) -> Tuple[str, str, Any]:
    norm = record.get("norm") or {}
    return (
        str(norm.get("norm_id") or ""),
        str(record.get("predicate") or ""),
        record.get("ts"),
    )


def audit_records(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Проверяет набор записей и возвращает отчёт."""
    issues: List[Dict[str, str]] = []
    ids = Counter()
    semantic: Dict[Tuple[str, str, Any], List[str]] = {}
    for record in records:
        if isinstance(record, dict):
            record_id = str(record.get("record_id") or "?")
            ids[record_id] += 1
            if _valid_date(record.get("ts")):
                semantic.setdefault(_semantic_key(record), []).append(record_id)
        issues.extend(audit_record(record))

    for record_id, count in ids.items():
        if count > 1:
            issues.append(
                _issue(
                    "duplicate_record_id",
                    "error",
                    record_id,
                    f"record_id встречается {count} раз",
                )
            )
    for key, record_ids in semantic.items():
        if len(record_ids) > 1:
            issues.append(
                _issue(
                    "duplicate_semantic",
                    "warning",
                    ", ".join(record_ids),
                    "совпадают norm_id, predicate и ts",
                )
            )

    errors = [issue for issue in issues if issue["severity"] == "error"]
    warnings = [issue for issue in issues if issue["severity"] == "warning"]
    return {
        "records": len(records),
        "errors": errors,
        "warnings": warnings,
        "error_count": len(errors),
        "warning_count": len(warnings),
        "by_code": dict(Counter(issue["code"] for issue in issues).most_common()),
        "predicates": dict(
            Counter(str(record.get("predicate")) for record in records).most_common()
        ),
        "with_date": sum(1 for record in records if record.get("ts")),
        "without_date": sum(1 for record in records if not record.get("ts")),
    }


def render_date_review(records: Sequence[Dict[str, Any]]) -> str:
    redactor = Redactor()
    lines = [
        "# Даты для проверки экспертом",
        "",
        "| Запись | Норма | Изменяющий акт | Координата | Найденная дата |",
        "|---|---|---|---|---|",
    ]
    count = 0
    for record in records:
        if not isinstance(record, dict) or record.get("ts") is not None:
            continue
        evidence = record.get("evidence_quote")
        found = _date_from_text(evidence) if isinstance(evidence, str) else None
        if not found:
            continue
        norm = record.get("norm") if isinstance(record.get("norm"), dict) else {}
        source = record.get("source") if isinstance(record.get("source"), dict) else {}
        values = [record.get("record_id"), norm.get("norm_id"),
                  record.get("amending_doc"), source.get("coord"), found]
        cells = [
            str(redactor.scrub(str(value or "—"))).replace("|", "\\|")
            .replace("\r", " ").replace("\n", " ")
            for value in values
        ]
        lines.append("| " + " | ".join(cells) + " |")
        count += 1
    lines.extend(["", f"Записей для проверки: {count}.", ""])
    return "\n".join(lines)


def render_audit_report(report: Dict[str, Any], source: str = "") -> str:
    """Формирует markdown-отчёт аудита."""
    lines = [
        "# Аудит калибровочных записей",
        "",
    ]
    if source:
        lines.extend([f"Источник: `{source}`.", ""])
    lines.extend(
        [
            f"- записей: {report['records']}",
            f"- ошибок: {report['error_count']}",
            f"- предупреждений: {report['warning_count']}",
            f"- с датой: {report['with_date']}",
            f"- без даты: {report['without_date']}",
            "",
            "## Распределение замечаний",
            "",
            "| Код | Записей |",
            "|---|---:|",
        ]
    )
    for code, count in report["by_code"].items():
        lines.append(f"| {code} | {count} |")
    lines.append("")
    for title, key in (("Ошибки", "errors"), ("Предупреждения", "warnings")):
        items = report[key]
        if not items:
            continue
        lines.extend([f"## {title}", ""])
        if key == "warnings":
            grouped: Dict[str, List[Dict[str, str]]] = {}
            for item in items:
                grouped.setdefault(item["code"], []).append(item)
            for code, group in grouped.items():
                lines.extend([f"### {code} ({len(group)})", ""])
                for item in group[:10]:
                    lines.append(
                        f"- `{item['record_id']}` — {item['message']}"
                    )
                if len(group) > 10:
                    lines.append(f"- … ещё {len(group) - 10}")
                lines.append("")
            continue
        for item in items[:100]:
            lines.append(
                f"- `{item['record_id']}` — {item['code']}: {item['message']}"
            )
        if len(items) > 100:
            lines.append(f"- … ещё {len(items) - 100}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
