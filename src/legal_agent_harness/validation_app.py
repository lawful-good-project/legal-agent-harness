"""Автономный контур экспертной проверки извлечения поправок (stdlib-only)."""
from __future__ import annotations
import datetime as dt, hashlib, html, json, os, re, secrets, urllib.request, urllib.error, uuid
from pathlib import Path
from string import Template
from typing import Any, Dict, List, Tuple

from .core import (
    CaseValidationError,
    EXPECTED_ALLOWED_FIELDS,
    redact,
    validate_case,
)
from .documents import SUPPORTED_EXTENSIONS, text_from_bytes as _text_from_bytes

PREDICATES = {"изменена", "дополнена", "введена", "изложена_в_новой_редакции", "признана_утратившей_силу", "исключена", "уточнена"}
MAX_UPLOAD = 20 * 1024 * 1024
FORM_DEFAULTS = {"authority": "не указан", "jurisdiction": "RU", "score": "", "comments": ""}

def _date(text: str) -> str | None:
    m = re.search(r"(?<!\d)(20\d{2})[.\-/](\d{1,2})(?:[.\-/](\d{1,2}))?", text)
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m and m.group(3) else (f"{m.group(1)}-{int(m.group(2)):02d}" if m else None)

def extract_graph(filename: str, data: bytes, authority: str = "не указан", jurisdiction: str = "OTHER") -> Dict[str, Any]:
    text = _text_from_bytes(filename, data)
    digest = hashlib.sha256(data).hexdigest()
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    date = _date(text)
    edges: List[Dict[str, Any]] = []
    records: List[Dict[str, Any]] = []
    pred_re = re.compile(
        r"(изложить|изменить|дополнить(?P<word_insertion>\s+слов(?:ом|ами)\b)?"
        r"|ввести|исключить"
        # Точка допустима внутри номера и в сокращении «ст.» перед номером.
        r"|признать(?:[^.]|(?<=\d)\.(?=\d)|(?<=\bст)\.(?=\s*\d)){0,50}утративш"
        r"|уточнить)",
        re.I,
    )
    article_number = r"[\s№]*(\d+(?:\.\d+)?)"
    art_re = re.compile(r"(?:стать[яю]|ст\.?)" + article_number, re.I)
    amendment_art_re = re.compile(r"(?:стать[яюи]|ст\.?)" + article_number, re.I)
    for i, line in enumerate(lines):
        pm = pred_re.search(line)
        am = (amendment_art_re if pm else art_re).search(line)
        if not (am or pm): continue
        article = am.group(1) if am else "не определена"
        raw = (pm.group(1).lower() if pm else "изменить")
        predicate = "дополнена" if "дополн" in raw else "введена" if "вве" in raw else "исключена" if "исключ" in raw else "признана_утратившей_силу" if "утратив" in raw else "уточнена" if "уточ" in raw else "изменена"
        if raw == "изложить":
            predicate = "изложена_в_новой_редакции"
        elif pm and pm.group("word_insertion"):
            predicate = "изменена"
        node_act, node_norm = f"act:{digest[:12]}", f"norm:{article}"
        records.append({"norm_id": f"document/article/{article}", "predicate": predicate, "subject": f"статья {article}", "object": filename, "effective_from": date, "effective_to": None, "change_description": line[:500], "confidence": 0.55 if not am or not pm else 0.75, "coordinate": f"строка {i+1}"})
        edges.append({"from": node_act, "to": node_norm, "relation": predicate, "evidence": line[:500], "coordinate": f"строка {i+1}"})
    if not records:
        records.append({"norm_id": "document/article/не определена", "predicate": "изменена", "subject": "не определено", "object": filename, "effective_from": date, "effective_to": None, "change_description": "Автоматическое извлечение не нашло явной формулы изменения.", "confidence": 0.1, "coordinate": "не определена"})
    norm_nodes = {}
    for record in records:
        node_id = f"norm:{record['norm_id'].split('/')[-1]}"
        norm_nodes.setdefault(
            node_id, {"id": node_id, "type": "norm", "label": record["subject"]}
        )
    return {"schema_version": 1, "document": {"filename": filename, "sha256": digest, "authority": authority, "jurisdiction": jurisdiction, "effective_date": date}, "nodes": [{"id": f"act:{digest[:12]}", "type": "amending_act", "label": filename}] + list(norm_nodes.values()), "edges": edges, "records": records, "text_stats": {"lines": len(lines), "characters": len(text)}}

def build_case(graph: Dict[str, Any]) -> Dict[str, Any]:
    r = graph["records"][0]; d = graph["document"]
    return {"case_id": "upload-" + uuid.uuid4().hex[:12], "source": {"authority": d["authority"], "jurisdiction": d["jurisdiction"], "doc_type": "amending_act", "identifier": d["filename"], "coordinate": r["coordinate"], "effective_date": d["effective_date"]}, "expected": {k: r[k] for k in ("norm_id", "predicate", "subject", "object", "effective_from", "effective_to", "change_description", "confidence")}}

def build_cases(graph: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Преобразует все записи графа в черновые кейсы в исходном порядке.

    ID состоит из SHA-256 документа и номера записи. Повторный экспорт того же
    графа сохраняет ID, включая несколько поправок к одной норме. До возврата
    проверяется каждый кейс; исходный граф не изменяется.
    """
    if not isinstance(graph, dict):
        raise CaseValidationError("граф должен быть JSON-объектом")
    document = graph.get("document")
    if not isinstance(document, dict):
        raise CaseValidationError("document должен быть JSON-объектом")
    records = graph.get("records")
    if not isinstance(records, list):
        raise CaseValidationError("records должен быть массивом записей поправок")
    digest = document.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
        raise CaseValidationError(
            "document.sha256 должен содержать 64 шестнадцатеричных символа"
        )

    # Группы хеша короче токена: общий Redactor сохраняет идентификатор кейса.
    document_id = "/".join(digest[i : i + 16].lower() for i in range(0, 64, 16))
    cases = []
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            raise CaseValidationError(f"records[{index - 1}] должен быть объектом")
        source = {
            "authority": document.get("authority"),
            "jurisdiction": document.get("jurisdiction"),
            "doc_type": "amending_act",
            "identifier": document.get("filename"),
            "coordinate": record.get("coordinate"),
        }
        if "effective_date" in document:
            source["effective_date"] = document["effective_date"]
        case = {
            "case_id": f"upload/{document_id}/{index}",
            "source": source,
            "expected": {
                key: record[key]
                for key in sorted(EXPECTED_ALLOWED_FIELDS)
                if key in record
            },
        }
        try:
            validate_case(case)
        except CaseValidationError as exc:
            raise CaseValidationError(f"records[{index - 1}]: {exc}") from exc
        cases.append(case)
    return cases

def review_record(graph: Dict[str, Any], score: int, comments: str, session_id: str) -> Dict[str, Any]:
    if not isinstance(score, int) or not 0 <= score <= 10: raise ValueError("Оценка должна быть целым числом от 0 до 10")
    # Как в форме ноутбука (notebooks/law_extract_fixed.ipynb): оценка ниже 10
    # означает найденные ошибки, и без комментария запись бесполезна для датасета.
    if score < 10 and not str(comments or "").strip(): raise ValueError("При оценке ниже 10 нужен комментарий: укажите найденные ошибки")
    # Запись уходит в журнал и в публичный датасет: свободный текст (комментарий эксперта и
    # фрагменты документа) чистится тем же redact(), что и отчёт прогона. Сначала redact,
    # потом обрезка: обрезанный email («ivanov@exa») регулярка уже не узнала бы.
    # Имя файла не публикуется: в нём бывают ФИО и e-mail («Иванов_договор.docx»), а
    # регулярками их не вычистить. Документ и так определяется sha256, поэтому вместо
    # имени — «act-<sha256[:12]>» и расширение (формат влияет на качество извлечения).
    source = graph["document"]
    ext = Path(source["filename"]).suffix.lower()
    label = f"act-{source['sha256'][:12]}" + (ext if ext in SUPPORTED_EXTENSIONS else "")
    document = {
        "filename": label,
        "sha256": source["sha256"],
        "authority": redact(source["authority"]),
        "jurisdiction": redact(source["jurisdiction"]),
        "effective_date": source["effective_date"],
    }
    records = [dict(redact(r), object=label) for r in graph["records"]]
    edges = [redact(e) for e in graph["edges"]]
    public = {"session_id": session_id, "created_at": dt.date.today().isoformat(), "score": score, "comments": redact(comments)[:2000], "document": document, "records": records, "edges": edges, "expert_approved": True}
    return public

def append_review(path: str | Path, review: Dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f: f.write(json.dumps(review, ensure_ascii=False) + "\n")

def _template(name: str) -> Template:
    content = (Path(__file__).parent / "validation.html").read_text(encoding="utf-8")
    return Template(content.split(f'<template id="{name}">', 1)[1].split('</template>', 1)[0])


def render_form(result: Dict[str, Any] | None = None, message: str = "", values: Dict[str, str] | None = None) -> str:
    v = {k: html.escape(str((values or {}).get(k, d)), quote=True) for k, d in FORM_DEFAULTS.items()}
    result_html = ""
    if result:
        document = result.get("document") or {}
        records = result.get("records") or []
        nodes = result.get("nodes") or []
        edges = result.get("edges") or []
        stats = result.get("text_stats") or {}
        field_template = _template("field")
        card_template = _template("card")

        def card(title: str, data: Dict[str, Any], fields: Tuple[Tuple[str, str], ...]) -> str:
            rows = []
            for key, label in fields:
                value = data.get(key)
                value = "—" if value is None or value == "" else str(value)
                rows.append(field_template.substitute(label=html.escape(label), value=html.escape(value)))
            return card_template.substitute(title=html.escape(title), rows="".join(rows))

        record_fields = (("norm_id", "ID нормы"), ("predicate", "Тип изменения"),
                         ("subject", "Норма"), ("object", "Документ"),
                         ("effective_from", "Действует с"), ("effective_to", "Действует до"),
                         ("change_description", "Описание"), ("confidence", "Уверенность"),
                         ("coordinate", "Координата"))
        document_fields = (("filename", "Имя файла"), ("sha256", "SHA-256"),
                           ("authority", "Орган"), ("jurisdiction", "Юрисдикция"),
                           ("effective_date", "Дата действия"))
        node_fields = (("id", "ID"), ("type", "Тип"), ("label", "Название"))
        edge_fields = (("from", "От"), ("to", "К"), ("relation", "Отношение"),
                       ("evidence", "Фрагмент"), ("coordinate", "Координата"))
        record_cards = "".join(card(f"Запись {i}", item, record_fields) for i, item in enumerate(records, 1))
        node_cards = "".join(card(f"Узел {i}", item, node_fields) for i, item in enumerate(nodes, 1))
        edge_cards = "".join(card(f"Связь {i}", item, edge_fields) for i, item in enumerate(edges, 1))
        document_card = card("Документ", document, document_fields)
        stats_card = card("Статистика", {**stats, "schema_version": result.get("schema_version")},
                          (("schema_version", "Версия схемы"), ("lines", "Строк"), ("characters", "Символов")))
        raw = html.escape(json.dumps(result, ensure_ascii=False, indent=2))
        result_html = _template("result").substitute(
            record_count=len(records), node_count=len(nodes), edge_count=len(edges),
            record_cards=record_cards, document_card=document_card, stats_card=stats_card,
            node_cards=node_cards, edge_cards=edge_cards, raw=raw,
        )
    status = _template("status").substitute(message=html.escape(message)) if message else ""
    return _template("form").substitute(
        status=status, result_html=result_html, **v,
    )

def publish_hf(review: Dict[str, Any], token: str, repo_id: str = "lawful-good-project/legal-agent-calibrations") -> Tuple[bool, str]:
    if not token or not re.match(r"^hf_[A-Za-z0-9]+$", token): return False, "HF-токен не задан или имеет неверный формат"
    payload = json.dumps(review, ensure_ascii=False).encode("utf-8")
    path = f"validation/{review['session_id']}.json"
    # Hugging Face commit API принимает multipart operations; сохраняем токен только в Authorization.
    boundary = "----legalagent" + secrets.token_hex(8)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=operations\r\n\r\n" + json.dumps([{"key": path, "value": payload.decode("utf-8")}], ensure_ascii=False) + f"\r\n--{boundary}--\r\n").encode()
    req = urllib.request.Request(f"https://huggingface.co/api/datasets/{repo_id}/commit/main", data=body, method="POST", headers={"Authorization": f"Bearer {token}", "Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp: return True, f"Опубликовано: {resp.status}"
    except Exception as exc: return False, f"Публикация не выполнена ({type(exc).__name__}); локальная запись сохранена"
