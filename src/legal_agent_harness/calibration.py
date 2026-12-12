"""Импорт экспертно размеченных калибровок в кейсы harness.

Модуль читает выгрузку датасета lawful-good-project/legal-agent-calibrations
(records.jsonl) и превращает записи профиля amendment в кейсы, пригодные для
validate-cases и replay. Это офлайн-преобразование: сеть не используется.

Записи датасета содержат больше полей, чем допускает схема кейса (review,
provenance, figures, evidence_quote). Лишние поля отбрасываются, а юридически
значимые переносятся: норма, тип изменения, изменяющий акт, координата, дата
действия и описание.
"""

from __future__ import annotations

import copy
import math
import re
from collections import Counter
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .core import CaseValidationError, _iter_jsonl, validate_case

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

_DEFAULT_CONFIDENCE = 0.6
_CHANGE_DESCRIPTION_MAX = 2000


class CalibrationError(ValueError):
    """Выгрузка калибровок не соответствует ожидаемому формату."""


def load_calibration_records(path: str) -> List[Dict[str, Any]]:
    """Читает records.jsonl с проверкой JSON, BOM, комментариев и дублей ключей."""
    records: List[Dict[str, Any]] = []
    seen = set()
    for line_no, item in _iter_jsonl(path):
        if not isinstance(item, dict):
            raise CalibrationError(f"{path}:{line_no}: запись должна быть JSON-объектом")
        record_id = item.get("record_id")
        if not isinstance(record_id, str) or not record_id.strip():
            raise CalibrationError(f"{path}:{line_no}: отсутствует record_id")
        if record_id in seen:
            raise CalibrationError(
                f"{path}:{line_no}: повторяющийся record_id {record_id!r}"
            )
        seen.add(record_id)
        records.append(item)
    return records


_LAW_SLUGS = {
    "149-фз": "фз-149",
    "фз-об-информации": "фз-149",
    "фз-149": "фз-149",
    "316-фз": "фз-316",
    "фз-316": "фз-316",
    "фз-316-фз": "фз-316",
    "фз-316-о-патентных-поверенных": "фз-316",
    "фз-о-коммерческой-тайне": "фз-98-о-коммерческой-тайне",
    "фз-98-о-коммерческой-тайне": "фз-98-о-коммерческой-тайне",
}


def _law_slug(value: str) -> str:
    text = " ".join(str(value or "").split()).casefold().replace("ё", "е")
    if text in _LAW_SLUGS:
        return _LAW_SLUGS[text]
    match = re.search(r"(\d+)[- ]?фз", text)
    if match:
        return "фз-" + match.group(1)
    text = re.sub(r"[^a-z0-9а-я-]+", "-", text).strip("-")
    return text or "нпа"


def _canonical_suffix(suffix: str) -> str:
    suffix = re.sub(r"^статья-", "ст.", suffix.strip())
    match = re.match(r"^ч\.([0-9.\-]+)-ст\.([0-9.\-]+)$", suffix)
    if match:
        return f"ст.{match.group(2)}/ч.{match.group(1)}"
    match = re.match(r"^п\.([0-9.\-]+)-ст\.([0-9.\-]+)$", suffix)
    if match:
        return f"ст.{match.group(2)}/п.{match.group(1)}"
    return suffix


def normalize_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Приводит запись к каноническому norm_id/article/source_law.

    Функция не переименовывает record_id и не выдумывает даты или реквизиты
    акта. Она исправляет только структурные расхождения, которые встретились
    в открытых PR: префикс norm_id, пустой article и несовпадение source_law.
    """
    normalized = copy.deepcopy(record)
    norm = normalized.get("norm")
    if not isinstance(norm, dict):
        return normalized
    source_law = str(norm.get("source_law") or "").strip()
    norm_id = str(norm.get("norm_id") or "").strip()
    if not norm_id:
        norm_id = str(norm.get("article") or "").strip()
    if re.match(r"^(ст|статья|ч|п|абз|пп|не)[.-]", norm_id):
        prefix, suffix = "", norm_id
    elif "/" in norm_id:
        prefix, suffix = norm_id.split("/", 1)
    else:
        prefix, suffix = "", norm_id
    suffix = _canonical_suffix(suffix)
    slug = _law_slug(source_law)
    if not prefix or re.match(r"^(ст|статья|ч|п|абз|пп|не)[.-]", prefix):
        prefix = slug
    else:
        prefix = _law_slug(prefix)
    norm["norm_id"] = re.sub(r"/+", "/", f"{prefix}/{suffix}").lstrip("/")
    if not str(norm.get("article") or "").strip():
        norm["article"] = suffix or "не определено"
    norm["source_law"] = norm["norm_id"].split("/", 1)[0]
    normalized["norm"] = norm
    return normalized


def _authority_for(amending_doc: str) -> str:
    text = amending_doc.casefold().replace("ё", "е")
    if "правительств" in text:
        return "Правительство РФ"
    if "президент" in text or text.lstrip().startswith("указ"):
        return "Президент РФ"
    if "федеральн" in text and "закон" in text:
        return "Государственная Дума ФС РФ"
    if "приказ" in text:
        return "федеральный орган исполнительной власти"
    return "не указан"


def _subject(norm: Dict[str, Any]) -> str:
    law = str(norm.get("source_law") or "").strip()
    article = str(norm.get("article") or "").strip()
    clause = str(norm.get("clause") or "").strip()
    parts = [part for part in (law, article, clause) if part]
    return " ".join(parts) or "не установлено"


def _confidence(record: Dict[str, Any]) -> float:
    value = record.get("confidence", _DEFAULT_CONFIDENCE)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationError(
            f"{record.get('record_id')}: confidence должен быть числом"
        )
    if isinstance(value, float) and not math.isfinite(value):
        raise CalibrationError(
            f"{record.get('record_id')}: confidence должен быть конечным числом"
        )
    return float(min(1.0, max(0.0, value)))


def record_to_case(record: Dict[str, Any]) -> Dict[str, Any]:
    """Преобразует одну запись amendment в кейс схемы calibration_case."""
    if not isinstance(record, dict):
        raise CalibrationError("запись должна быть JSON-объектом")
    record = normalize_record(record)
    record_id = record.get("record_id")
    if not isinstance(record_id, str) or not record_id.strip():
        raise CalibrationError("у записи отсутствует record_id")
    profile = record.get("profile", "amendment")
    if profile != "amendment":
        raise CalibrationError(f"{record_id}: профиль {profile!r} не поддерживается")

    norm = record.get("norm")
    if not isinstance(norm, dict):
        raise CalibrationError(f"{record_id}: отсутствует объект norm")
    norm_id = norm.get("norm_id")
    if not isinstance(norm_id, str) or not norm_id.strip():
        raise CalibrationError(f"{record_id}: отсутствует norm.norm_id")

    predicate = record.get("predicate")
    if predicate not in AMENDMENT_PREDICATES:
        raise CalibrationError(f"{record_id}: недопустимый predicate {predicate!r}")

    amending_doc = record.get("amending_doc")
    if not isinstance(amending_doc, str) or not amending_doc.strip():
        raise CalibrationError(f"{record_id}: отсутствует amending_doc")
    amending_doc = " ".join(amending_doc.split())

    source_info = record.get("source")
    if not isinstance(source_info, dict):
        source_info = {}
    coordinate = str(source_info.get("coord") or "").strip()
    if not coordinate:
        raise CalibrationError(f"{record_id}: отсутствует source.coord")

    effective = record.get("ts")
    if effective is not None and not isinstance(effective, str):
        raise CalibrationError(f"{record_id}: ts должен быть строкой или null")

    description = str(record.get("change_ru") or "").strip()
    if not description:
        raise CalibrationError(f"{record_id}: отсутствует change_ru")
    description = description[:_CHANGE_DESCRIPTION_MAX]

    source = {
        "authority": _authority_for(amending_doc),
        "jurisdiction": "RU",
        "doc_type": "amending_act",
        "identifier": amending_doc,
        "coordinate": coordinate,
    }
    if effective:
        source["effective_date"] = effective

    expected = {
        "norm_id": norm_id.strip(),
        "predicate": predicate,
        "subject": _subject(norm),
        "object": amending_doc,
        "effective_from": effective,
        "effective_to": None,
        "change_description": description,
        "confidence": _confidence(record),
    }
    case = {"case_id": record_id, "source": source, "expected": expected}
    try:
        validate_case(case)
    except CaseValidationError as exc:
        raise CalibrationError(f"{record_id}: {exc}") from exc
    return case


def cases_from_records(records: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Преобразует все amendment-записи, сохраняя исходный порядок."""
    cases = []
    for record in records:
        if record.get("profile", "amendment") != "amendment":
            continue
        cases.append(record_to_case(record))
    return cases


def _counts(values: Iterable[str]) -> List[Tuple[str, int]]:
    return Counter(values).most_common()


def analyze_records(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Сводка размеченных записей: типы изменений, нормы, акты, пробелы."""
    amendments = [r for r in records if r.get("profile", "amendment") == "amendment"]
    return {
        "records": len(records),
        "amendments": len(amendments),
        "other_profiles": len(records) - len(amendments),
        "predicates": _counts(str(r.get("predicate") or "") for r in amendments),
        "source_laws": _counts(
            str((r.get("norm") or {}).get("source_law") or "") for r in amendments
        ),
        "amending_docs": _counts(str(r.get("amending_doc") or "") for r in amendments),
        "with_evidence": sum(
            1 for r in amendments if str(r.get("evidence_quote") or "").strip()
        ),
        "with_before_after": sum(
            1
            for r in amendments
            if r.get("before_ru") is not None or r.get("after_ru") is not None
        ),
        "granularity": _counts(str(r.get("granularity") or "") for r in amendments),
    }


def analyze_sessions(paths: Iterable[str]) -> Dict[str, Any]:
    """Сводка событий калибровочных сессий: финалы и замечания экспертов."""
    sessions = 0
    events = 0
    finals = 0
    approved = 0
    review_notes: List[str] = []
    for path in paths:
        sessions += 1
        for _line_no, item in _iter_jsonl(path):
            if not isinstance(item, dict):
                continue
            events += 1
            role = item.get("role")
            payload = item.get("payload") or {}
            if role == "final":
                finals += 1
                if item.get("expert_approved") is True:
                    approved += 1
            elif role == "expert_review":
                note = str(payload.get("note_ru") or "").strip()
                if note:
                    review_notes.append(note)
    return {
        "sessions": sessions,
        "events": events,
        "finals": finals,
        "approved": approved,
        "expert_reviews": len(review_notes),
        "review_notes": review_notes,
    }


def _table(title: str, rows: Sequence[Tuple[str, int]]) -> List[str]:
    lines = [f"## {title}", "", "| Значение | Записей |", "|---|---:|"]
    lines.extend(f"| {value or '(пусто)'} | {count} |" for value, count in rows)
    lines.append("")
    return lines


def render_insights(
    records: Sequence[Dict[str, Any]],
    sessions: Optional[Dict[str, Any]] = None,
    snapshot_date: Optional[str] = None,
) -> str:
    """Формирует markdown-сводку по выгрузке калибровок."""
    stats = analyze_records(records)
    lines = [
        "# Сводка калибровочного датасета",
        "",
        f"Дата снимка: {snapshot_date or date.today().isoformat()}.",
        "",
        f"- записей всего: {stats['records']}",
        f"- amendment: {stats['amendments']}",
        f"- других профилей: {stats['other_profiles']}",
        f"- с дословной цитатой: {stats['with_evidence']}",
        f"- с before/after: {stats['with_before_after']}",
        "",
    ]
    lines.extend(_table("Типы изменений", stats["predicates"]))
    lines.extend(_table("Изменяемые законы", stats["source_laws"]))
    lines.extend(_table("Изменяющие акты", stats["amending_docs"]))
    lines.extend(_table("Точность даты", stats["granularity"]))
    if sessions:
        lines.extend(
            [
                "## Сессии экспертной проверки",
                "",
                f"- сессий: {sessions['sessions']}",
                f"- событий: {sessions['events']}",
                f"- final: {sessions['finals']}",
                f"- одобрено экспертом: {sessions['approved']}",
                f"- expert_review с текстом: {sessions['expert_reviews']}",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"