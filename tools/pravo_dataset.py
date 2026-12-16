#!/usr/bin/env python
# SPDX-License-Identifier: GPL-3.0-or-later
"""Сборка датасета «норма → будет ли изменена» из pravo.gov.ru или локальных НПА.

Результат совпадает по схеме с обучающим датасетом Norm Change RU: на каждую
норму (статья/пункт) — снимок документа на дату публикации, метка «изменена в
течение горизонта», тип изменения и срок.

Источники:

* ``--from-scraper DIR`` — результат ``tools/pravo_scraper.py``: карточки
  документов, тексты и рёбра-кандидаты в поправки;
* ``--eo-number`` — загрузить акты с портала публикации (нужна сеть);
* ``--local DIR`` — локальные PDF/TXT/HTML/DOCX/RTF; связи изменений ищутся
  по ссылкам внутри текстов.

Только стандартная библиотека. Parquet — по флагу ``--parquet`` и только если
установлен pyarrow.

Примеры:

    python tools/pravo_dataset.py --from-scraper out/pravo --out out/dataset
    python tools/pravo_dataset.py --local corpus --out out/dataset_local
    python tools/pravo_dataset.py --self-test
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ART_RE = re.compile(r"^\s*Статья\s+([0-9]+(?:[.-][0-9]+)*)\s*\.?", re.M)
POINT_RE = re.compile(r"^\s*(?:п\.\s*)?(\d{1,3}(?:\.\d{1,3})*)\s*[.)]\s+", re.M)
ACT_REF = re.compile(
    r"\b(?:стать[яиюе]|статьей)\s+([0-9]+(?:[.-][0-9]+)*)|"
    r"\bпункт(?:а|у|ом|е|ы|ов)?\s+([0-9]+(?:\.[0-9]+)*)",
    re.IGNORECASE,
)

KIND_BY_PREFIX = (
    ("федеральный конституционный закон", "Федеральный конституционный закон"),
    ("федеральный закон", "Федеральный закон"),
    ("указ", "Указ"),
    ("постановление", "Постановление"),
    ("распоряжение", "Распоряжение"),
    ("приказ", "Приказ"),
    ("закон", "Закон"),
    ("решение", "Решение"),
    ("кодекс", "Кодекс"),
)

# Субъекты РФ для определения региона по органу публикации.
SUBJECTS = (
    "Алтайский край", "Амурская область", "Архангельская область",
    "Астраханская область", "Белгородская область", "Брянская область",
    "Владимирская область", "Волгоградская область", "Вологодская область",
    "Воронежская область", "Еврейская автономная область",
    "Забайкальский край", "Ивановская область", "Иркутская область",
    "Кабардино-Балкарская Республика", "Калининградская область",
    "Калужская область", "Камчатский край", "Карачаево-Черкесская Республика",
    "Кемеровская область", "Кировская область", "Костромская область",
    "Краснодарский край", "Красноярский край", "Курганская область",
    "Курская область", "Ленинградская область", "Липецкая область",
    "Магаданская область", "Московская область", "Мурманская область",
    "Ненецкий автономный округ", "Нижегородская область",
    "Новгородская область", "Новосибирская область", "Омская область",
    "Оренбургская область", "Орловская область", "Пензенская область",
    "Пермский край", "Приморский край", "Псковская область",
    "Республика Адыгея", "Республика Алтай", "Республика Башкортостан",
    "Республика Бурятия", "Республика Дагестан", "Республика Ингушетия",
    "Республика Карелия", "Республика Коми", "Республика Крым",
    "Республика Марий Эл", "Республика Мордовия", "Республика Саха (Якутия)",
    "Республика Северная Осетия — Алания", "Республика Татарстан",
    "Республика Тыва", "Республика Хакасия", "Ростовская область",
    "Рязанская область", "Самарская область", "Саратовская область",
    "Сахалинская область", "Свердловская область", "Смоленская область",
    "Ставропольский край", "Тамбовская область", "Тверская область",
    "Томская область", "Тульская область", "Тюменская область",
    "Удмуртская Республика", "Ульяновская область", "Хабаровский край",
    "Ханты-Мансийский автономный округ — Югра", "Челябинская область",
    "Чеченская Республика", "Чувашская Республика", "Чукотский автономный округ",
    "Ямало-Ненецкий автономный округ", "Ярославская область", "Москва",
    "Санкт-Петербург", "Севастополь",
)
def _subject_pattern(name: str) -> "re.Pattern":
    """Шаблон с учётом падежей: «Свердловской области» тоже субъект."""
    words = []
    for word in name.split():
        stem = word[: max(4, len(word) - 2)]
        words.append(re.escape(stem) + r"\w*")
    return re.compile(r"\b" + r"\s+".join(words), re.IGNORECASE)


SUBJECT_PATTERNS = sorted(((name, _subject_pattern(name)) for name in SUBJECTS),
                          key=lambda item: -len(item[0]))
MONTH_NAMES = ("января", "февраля", "марта", "апреля", "мая", "июня",
               "июля", "августа", "сентября", "октября", "ноября", "декабря")
MONTHS = {name: number for number, name in enumerate(MONTH_NAMES, 1)}
FEDERAL_AUTHORITY = re.compile(
    r"Российской Федерации|Российская Федерация|Президент[а-я]* Российской|"
    r"Правительств[оа] Российской|Федеральн(?:ая|ое|ый|ых) (?:служб|агентств|"
    r"министерств|собрани|суд)|Министерств[оа] [^,;]{0,60}Российской",
    re.IGNORECASE)
MUNICIPAL = re.compile(
    r"муниципальн|сельсовет|сельского поселения|городского поселения|"
    r"городского округа|муниципального района|администрация города",
    re.IGNORECASE,
)

TOPICS = {
    "налоги и сборы": r"налог|акциз|сбор[аы]?\b|ндфл|ставк[аи]|вычет",
    "бюджет и финансы": r"бюджет|субсиди|дотаци|финансир|казна|кредит|займ",
    "социальная защита": r"социальн|пенси|пособи|инвалид|ветеран|многодетн|опек",
    "труд и занятость": r"труд[аоу]|работник|заработн|занятост|ваканси|отпуск",
    "здравоохранение": r"медицин|здоров|лекарств|санитарн|вакцин|поликлиник",
    "образование": r"образовани|школ|учащ|обучающ|детск[а-я]* сад|вуз|аттестац",
    "ЖКХ и благоустройство": r"жилищн|коммунальн|капитальн[а-я]* ремонт|благоустройств|отход|тариф",
    "земля и имущество": r"земельн|имуществ|аренд|кадастр|недвижим",
    "транспорт и дороги": r"транспорт|дорожн|автомобильн|перевозк|маршрут|пассажир",
    "госвласть и выборы": r"выбор|избират|депутат|устав|регламент",
    "безопасность и ЧС": r"безопасност|чрезвычайн|пожарн|терроризм",
    "экология и природа": r"окружающ[а-я]* сред|природ|эколог|лесн|водн|недр|животн",
}
TOPIC_PATTERNS = [(name, re.compile(pattern, re.IGNORECASE))
                  for name, pattern in TOPICS.items()]

# Тип изменения по предикату портала.
PREDICATE_TYPES = (
    ("признана_утратившей_силу", "repeal_norm", "0.9-1.0"),
    ("изложена_в_новой_редакции", "restructure", "0.5-0.7"),
    ("дополнена", "clarify", "0.1-0.3"),
    ("исключена", "replace_value", "0.3-0.5"),
    ("введена", "clarify", "0.1-0.3"),
    ("уточнена", "clarify", "0.1-0.3"),
    ("изменена", "replace_value", "0.3-0.5"),
)

COLUMNS = [
    "record_id", "segment", "snapshot_date", "horizon_months", "kind", "region",
    "level", "branch", "doc_date", "doc_number", "age_months", "editions",
    "edges_in_doc", "article_no", "point_no", "position", "siblings", "text",
    "char_len", "hist_events", "hist_last_event", "hist_mean_weight",
    "will_change", "first_change_date", "time_to_change_months", "change_types",
    "change_magnitude", "act_number",
]

DEFAULT_CUTS = ("2024-01-01", "2025-01-01", "2025-07-01")


class DatasetError(Exception):
    """Ожидаемая ошибка сборки датасета."""


# --- Даты и раскладка --------------------------------------------------------


def add_months(iso: str, months: int) -> str:
    year, month, day = (int(part) for part in iso.split("-"))
    shifted = month - 1 + months
    year += shifted // 12
    month = shifted % 12 + 1
    return f"{year:04d}-{month:02d}-{min(day, 28):02d}"


def months_between(early: str, late: str) -> int:
    return (int(late[:4]) - int(early[:4])) * 12 + (int(late[5:7]) - int(early[5:7]))


def split_of(snapshot: str, cuts=DEFAULT_CUTS) -> str:
    train_cut, val_cut, test_cut = cuts
    if snapshot < train_cut:
        return "train"
    if snapshot < val_cut:
        return "val"
    if snapshot < test_cut:
        return "test"
    return "drop"


# --- Текст и нормы -----------------------------------------------------------


def meaningful(body: str) -> bool:
    return sum(ch.isalpha() for ch in body[:200]) >= 15


def split_units(text: str, max_units: int = 0) -> list:
    """Статья → пункт, иначе пункт по всему тексту, иначе документ целиком."""
    units = []
    art_iter = ART_RE.finditer(text)
    current = next(art_iter, None)
    if current is not None:
        while current is not None:
            following = next(art_iter, None)
            end = following.start() if following else len(text)
            body = text[current.start():end]
            article = current.group(1).rstrip(".") or "0"
            point_iter = POINT_RE.finditer(body)
            point = next(point_iter, None)
            if point is None:
                if meaningful(body):
                    units.append((article, "0", body))
                    if max_units and len(units) >= max_units:
                        return units
                current = following
                continue
            while point is not None:
                nxt = next(point_iter, None)
                seg_end = nxt.start() if nxt else len(body)
                segment = body[point.start():seg_end]
                if meaningful(segment):
                    units.append((article, point.group(1), segment))
                    if max_units and len(units) >= max_units:
                        return units
                point = nxt
            current = following
        return units
    point_iter = POINT_RE.finditer(text)
    point = next(point_iter, None)
    if point is not None:
        while point is not None:
            nxt = next(point_iter, None)
            seg_end = nxt.start() if nxt else len(text)
            segment = text[point.start():seg_end]
            if meaningful(segment):
                units.append(("0", point.group(1), segment))
                if max_units and len(units) >= max_units:
                    return units
            point = nxt
        if units:
            return units
    return [("0", "0", text)] if text.strip() else []


def branch_of(text: str) -> str:
    best, score = "прочее", 0
    for name, pattern in TOPIC_PATTERNS:
        found = len(pattern.findall(text))
        if found > score:
            best, score = name, found
    return best


def _text_of(value) -> str:
    """Строка из значения API: строка, словарь с name или список."""
    if isinstance(value, dict):
        return str(value.get("name") or value.get("title") or "")
    if isinstance(value, list):
        return " ".join(_text_of(item) for item in value)
    return str(value or "")


def iso_date(value) -> str:
    """Дата API: «2022-11-02T00:00:00» → «2022-11-02»."""
    text = str(value or "")
    return text[:10] if len(text) >= 10 else ""


def kind_of(raw: dict) -> str:
    for source in (raw.get("document_type"), raw.get("documentType"),
                   raw.get("name"), raw.get("title")):
        text = " ".join(_text_of(source).split()).casefold()
        if not text:
            continue
        for prefix, kind in KIND_BY_PREFIX:
            if text.startswith(prefix) or f" {prefix} " in f" {text} ":
                return kind
    return "не определён"


def authority_text(raw: dict) -> str:
    parts = []
    for key in ("authorities", "signatory_authorities", "signatoryAuthorities",
                "authority"):
        value = raw.get(key)
        if isinstance(value, list):
            parts.extend(_text_of(item) for item in value)
        elif value:
            parts.append(_text_of(value))
    return " ".join(parts)


def region_of(raw: dict) -> str:
    if is_federal(raw):
        return "Российская Федерация"
    text = authority_text(raw)
    for name, pattern in SUBJECT_PATTERNS:
        if pattern.search(text):
            return name
    return "Не определён"


def is_federal(raw: dict) -> bool:
    return kind_of(raw).startswith("Федеральный") or bool(
        FEDERAL_AUTHORITY.search(authority_text(raw)))


def level_of(raw: dict) -> str:
    if is_federal(raw):
        return "федеральный"
    if MUNICIPAL.search(authority_text(raw)):
        return "муниципальный"
    return "региональный"


def segment_of(level: str) -> str:
    return "federal" if level == "федеральный" else "regional"


# --- Координаты норм и типы изменений ---------------------------------------


def parse_coordinate(value) -> tuple:
    """«пункт 2 статьи 5» → ("5", "2"); «статья 3» → ("3", None)."""
    if not value:
        return None, None
    text = str(value)
    article = None
    point = None
    match = re.search(
        r"стать[яиюе]\s+([0-9]+(?:[.-][0-9]+)*)", text, re.IGNORECASE
    )
    if match:
        article = match.group(1)
    match = re.search(r"(?<!под)пункт(?:а|у|ом|е|ы|ов)?\s+([0-9]+(?:\.[0-9]+)*)",
                      text, re.IGNORECASE)
    if match:
        point = match.group(1)
    match = re.search(r"подпункт(?:а|у|ом|е|ы|ов)?\s+([0-9]+(?:\.[0-9]+)*)",
                      text, re.IGNORECASE)
    if match and point is None:
        point = match.group(1)
    return article, point


def change_types_of(predicate, text: str) -> list:
    types = []
    for name, change_type, _ in PREDICATE_TYPES:
        if predicate == name and change_type not in types:
            types.append(change_type)
            break
    low = text.casefold()
    if "индексац" in low or "коэффициент" in low:
        types.append("indexation")
    return types


def magnitude_of(predicate) -> str | None:
    for name, _, magnitude in PREDICATE_TYPES:
        if predicate == name:
            return magnitude
    return None


# --- Источники ---------------------------------------------------------------


def load_scraper_output(directory: Path) -> tuple:
    """Карточки документов и рёбра из каталога, собранного pravo_scraper."""
    manifest_path = directory / "manifest.json"
    if not manifest_path.exists():
        raise DatasetError(f"нет manifest.json в {directory}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cards = {}
    for path in sorted((directory / "documents").glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        cards[record["eo_number"]] = record
    edges = manifest.get("edges") or []
    if not cards:
        raise DatasetError("в выгрузке нет документов (documents/*.json)")
    return cards, edges


def body_coordinates(text: str) -> list:
    """Номера норм, которые меняет акт: «в пункте 5», «пункт 2 изложить»."""
    found = []
    patterns = (
        r"(?:в|В)\s+(?:пункте|пунктах|абзаце|подпункте|части)\s+"
        r"([0-9]+(?:\.[0-9]+)*)",
        r"пункт\w*\s+([0-9]+(?:\.[0-9]+)*)\s+(?:изложить|дополнить|исключить|"
        r"признать|заменить|считать)",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            value = match.group(1)
            if value not in found:
                found.append(value)
    return found


def load_local_corpus(directory: Path, body_coordinates_enabled: bool = False) -> tuple:
    """Локальные документы: текст читается тем же модулем, что и в harness."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from legal_agent_harness.documents import load_documents

    docs = load_documents([directory])
    cards, edges = {}, []
    for doc in docs:
        text = doc.text or ""
        digest = hashlib.sha256(str(doc.relative_path).encode("utf-8")).hexdigest()
        eo_number = "local-" + digest[:12]
        requisites = document_requisites(text)
        cards[eo_number] = {
            "eo_number": eo_number,
            "source_url": str(doc.relative_path),
            "name": requisites["name"],
            "number": requisites["number"],
            "document_date": requisites["date"],
            "publication_date": requisites["date"],
            "document_type": requisites["kind"],
            "authorities": [requisites["authority"]] if requisites["authority"] else [],
            "text_pages": [{"page": 1, "text": text}],
            "text_status": "extracted_unverified",
        }
    # Связи изменений: ссылки внутри локальных текстов на другие локальные акты.
    by_key = {}
    for eo_number, card in cards.items():
        by_key[document_key(card)] = eo_number
    for eo_number, card in list(cards.items()):
        text = "\n".join(page.get("text", "") for page in card["text_pages"])
        own_key = document_key(card)
        for reference in extract_references(text):
            target = reference["target"]
            key = (kind_of({"document_type": target["document_type"]}),
                   target["document_date"], normalize_number(target["number"]))
            if key == own_key:
                continue
            hit = by_key.get(key)
            if not hit or hit == eo_number:
                continue
            edge = {
                "from_eo_number": eo_number,
                "target_eo_number": hit,
                "relation": "amendment_candidate",
                "predicate": reference["predicate"],
                "norm_coordinate": reference["coordinate"],
            }
            edges.append(edge)
            if body_coordinates_enabled and not reference["coordinate"]:
                for value in body_coordinates(text)[:20]:
                    edges.append({**edge, "norm_coordinate": f"пункт {value}"})
    return cards, edges


def document_requisites(text: str) -> dict:
    """Реквизиты локального акта из первых строк или имени файла."""
    head = "\n".join(text.splitlines()[:12])
    kind = "не определён"
    for prefix, name in KIND_BY_PREFIX:
        if re.search(rf"\b{prefix}", head, re.IGNORECASE):
            kind = name
            break
    date_match = re.search(r"от\s+(\d{1,2})\.(\d{1,2})\.(\d{4})", head)
    month_match = None if date_match else re.search(
        r"от\s+(\d{1,2})\s+(" + "|".join(MONTH_NAMES) + r")\s+(\d{4})",
        head, re.IGNORECASE)
    number_match = re.search(r"(?:№|N)\s*([0-9А-Яа-яA-Za-z][\w/–-]*)", head)
    authority = ""
    for line in text.splitlines()[:8]:
        stripped = line.strip()
        if len(stripped) < 8:
            continue
        letters = [ch for ch in stripped if ch.isalpha()]
        if letters and sum(ch.isupper() for ch in letters) / len(letters) >= 0.7:
            authority = stripped
            break
    name = ""
    for line in text.splitlines()[:25]:
        stripped = " ".join(line.split())
        if stripped.lower().startswith(("о ", "об ")) and len(stripped) > 12:
            name = stripped
            break
    iso_date = ""
    if date_match:
        day, month, year = date_match.groups()
        iso_date = f"{year}-{int(month):02d}-{int(day):02d}"
    elif month_match:
        day, month, year = month_match.groups()
        iso_date = f"{year}-{MONTHS[month.casefold()]:02d}-{int(day):02d}"
    return {"kind": kind, "date": iso_date, "number": number_match.group(1) if number_match else "",
            "authority": authority, "name": name}


def extract_references(text: str) -> list:
    """Ссылки на другие акты с предикатом; используется для локальных связей."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import pravo_scraper
    except Exception:  # pragma: no cover - модуль есть в репозитории
        return []
    references = []
    flat = " ".join(text.split())
    # OCR часто читает «№» как «Л:», «N"», «&!» — это ломает разбор реквизитов.
    flat = re.sub(r"(?<![\w])(?:Л[:'’.]|&!|No\.?|N[°º])\s*(?=[0-9])", "№ ", flat)
    header = flat[:500]
    for match in pravo_scraper.REFERENCE.finditer(flat):
        try:
            doc_date = pravo_scraper.reference_date(match["date"])
        except (ValueError, KeyError):
            continue
        kind, issuer = pravo_scraper.label_key(match["label"])
        start = max(0, match.start() - 160)
        before = flat[start:match.start()]
        predicate = (pravo_scraper.find_predicate(before, nearest=True)
                     or pravo_scraper.find_predicate(header, nearest=True))
        if not predicate:
            low = header.casefold()
            if "внесении изменений" in low or "внести изменения" in low:
                predicate = "изменена"
            elif "признании утратившим силу" in low:
                predicate = "признана_утратившей_силу"
            elif "изложении" in low and "новой редакции" in low:
                predicate = "изложена_в_новой_редакции"
        if not predicate:
            continue
        article, point = parse_coordinate(before)
        coordinate = " ".join(part for part in (
            f"статья {article}" if article else "",
            f"пункт {point}" if point else "") if part) or None
        references.append({
            "target": {
                "document_type": kind,
                "authority": issuer,
                "document_date": doc_date,
                "number": pravo_scraper.normalize_number(match["number"]),
            },
            "predicate": predicate,
            "coordinate": coordinate,
        })
    return references


def normalize_number(value) -> str:
    return re.sub(r"[–—]", "-", str(value or "")).strip().rstrip("-").casefold()


def document_key(card: dict) -> tuple:
    return (kind_of(card), card.get("document_date") or "",
            normalize_number(card.get("number")))


# --- Сборка записей ----------------------------------------------------------


def build_records(cards: dict, edges: list, horizon: int = 12,
                  max_units: int = 40, cuts=DEFAULT_CUTS,
                  keep_all: bool = False, strict_coordinates: bool = False) -> list:
    """Записи датасета: по одной на норму каждого документа."""
    events = {}
    edges_in_doc = {}
    for edge in edges:
        if edge.get("relation") != "amendment_candidate":
            continue
        target = edge.get("target_eo_number")
        source = edge.get("from_eo_number")
        if not target or target not in cards:
            continue
        source_card = cards.get(source) or {}
        act_date = source_card.get("document_date") or ""
        if not act_date:
            target_ref = (edge.get("target") or {})
            act_date = target_ref.get("document_date") or ""
        if not act_date:
            continue
        edges_in_doc[target] = edges_in_doc.get(target, 0) + 1
        article, point = parse_coordinate(edge.get("norm_coordinate"))
        if strict_coordinates and article is None and point is None:
            continue
        events.setdefault(target, []).append({
            "act_date": act_date,
            "act_number": source_card.get("number") or "",
            "predicate": edge.get("predicate"),
            "article": article,
            "point": point,
        })

    records = []
    for eo_number, card in cards.items():
        text = "\n".join(page.get("text", "") for page in card.get("text_pages") or [])
        if not text.strip():
            continue
        units = split_units(text, max_units=max_units)
        if not units:
            continue
        kind = kind_of(card)
        region = region_of(card)
        level = level_of(card)
        segment = segment_of(level)
        snapshot = (iso_date(card.get("publication_date"))
                    or iso_date(card.get("publishDateShort"))
                    or iso_date(card.get("document_date")))
        if not snapshot or len(snapshot) != 10:
            continue
        doc_date = iso_date(card.get("document_date")) or snapshot
        window_end = add_months(snapshot, horizon)
        doc_events = events.get(eo_number, [])
        for position, (article, point, body) in enumerate(units):
            matched = []
            for event in doc_events:
                if event["article"] and event["article"] != article:
                    continue
                if event["point"] and event["point"] != point:
                    continue
                matched.append(event)
            matched = [e for e in matched if snapshot < e["act_date"] <= window_end]
            matched.sort(key=lambda e: e["act_date"])
            first = matched[0] if matched else None
            record = {
                "record_id": f"PRAVO|{segment}|{eo_number}|{article}|{point}|{snapshot}",
                "segment": segment,
                "snapshot_date": snapshot,
                "horizon_months": horizon,
                "kind": kind,
                "region": region,
                "level": level,
                "branch": branch_of(body),
                "doc_date": doc_date,
                "doc_number": card.get("number") or "",
                "age_months": max(0, months_between(doc_date, snapshot)),
                "editions": 0,
                "edges_in_doc": edges_in_doc.get(eo_number, 0),
                "article_no": article,
                "point_no": point,
                "position": position,
                "siblings": len(units),
                "text": body.strip()[:2000],
                "char_len": len(body),
                "hist_events": 0,
                "hist_last_event": None,
                "hist_mean_weight": None,
                "will_change": bool(first),
                "first_change_date": first["act_date"] if first else None,
                "time_to_change_months": (months_between(snapshot, first["act_date"])
                                          if first else None),
                "change_types": ";".join(change_types_of(first["predicate"], body))
                                if first else "",
                "change_magnitude": magnitude_of(first["predicate"]) if first else None,
                "act_number": first["act_number"] if first else None,
            }
            if not keep_all and split_of(snapshot, cuts) == "drop":
                continue
            records.append(record)
    return records


def summarize(records: list) -> dict:
    total = len(records)
    positives = sum(1 for record in records if record["will_change"])
    by_split, by_segment, by_level, by_kind = {}, {}, {}, {}
    for record in records:
        split = split_of(record["snapshot_date"])
        by_split[split] = by_split.get(split, 0) + 1
        by_segment[record["segment"]] = by_segment.get(record["segment"], 0) + 1
        by_level[record["level"]] = by_level.get(record["level"], 0) + 1
        by_kind[record["kind"]] = by_kind.get(record["kind"], 0) + 1
    return {
        "records": total,
        "positives": positives,
        "positive_rate": round(positives / total, 4) if total else 0.0,
        "by_split": by_split,
        "by_segment": by_segment,
        "by_level": by_level,
        "by_kind": dict(sorted(by_kind.items(), key=lambda item: -item[1])[:10]),
        "built_at": datetime.now(timezone.utc).isoformat(),
    }


def write_jsonl(records: list, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for record in records:
            row = {key: record[key] for key in COLUMNS}
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_parquet(records: list, path: Path) -> None:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise DatasetError(
            "для --parquet нужен pyarrow: pip install pyarrow"
        ) from exc
    rows = [{key: record[key] for key in COLUMNS} for record in records]
    table = pa.Table.from_pylist(rows)
    pq.write_table(table, path, compression="zstd")


# --- Самопроверка ------------------------------------------------------------


def self_test() -> int:
    """Проверка на встроенных образцах из tests/fixtures/pravo_dataset."""
    root = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "pravo_dataset"
    cards, edges = load_scraper_output(root)
    records = build_records(cards, edges)
    checks = []
    checks.append(("есть записи", len(records) > 0))
    positives = [record for record in records if record["will_change"]]
    checks.append(("есть положительные", len(positives) > 0))
    checks.append(("есть отрицательные", len(positives) < len(records)))
    checks.append(("схема совпадает",
                   all(set(record) >= set(COLUMNS) for record in records)))
    checks.append(("федеральные есть",
                   any(record["segment"] == "federal" for record in records)))
    checks.append(("региональные есть",
                   any(record["segment"] == "regional" for record in records)))
    checks.append(("сплиты есть",
                   all(record["snapshot_date"] for record in records)))
    for record in positives:
        end = add_months(record["snapshot_date"], record["horizon_months"])
        checks.append(("правка внутри горизонта",
                       record["snapshot_date"] < record["first_change_date"] <= end))
    failures = [name for name, ok in checks if not ok]
    print(json.dumps({
        "records": len(records),
        "positives": len(positives),
        "checks": len(checks),
        "failed": failures,
    }, ensure_ascii=False, indent=2))
    if failures:
        print("SELF-TEST FAILED", file=sys.stderr)
        return 1
    print("SELF-TEST OK")
    return 0


# --- Командная строка --------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Датасет «норма → изменение» из pravo.gov.ru или локальных НПА")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--from-scraper", type=Path,
                        help="каталог выгрузки tools/pravo_scraper.py")
    source.add_argument("--local", type=Path, help="каталог локальных документов")
    source.add_argument("--eo-number", action="append",
                        help="номер публикации на pravo.gov.ru (16 цифр)")
    source.add_argument("--self-test", action="store_true",
                        help="проверка на встроенных образцах")
    parser.add_argument("--out", type=Path, help="каталог результата")
    parser.add_argument("--horizon", type=int, default=12,
                        help="горизонт прогноза в месяцах (по умолчанию 12)")
    parser.add_argument("--max-units", type=int, default=40,
                        help="максимум норм на документ (по умолчанию 40)")
    parser.add_argument("--parquet", action="store_true",
                        help="дополнительно записать Parquet (нужен pyarrow)")
    parser.add_argument("--download-pdf", action="store_true",
                        help="скачать PDF при загрузке с портала")
    parser.add_argument("--pdftotext", help="путь к pdftotext для текстового слоя")
    parser.add_argument("--http", action="store_true",
                        help="использовать HTTP, если HTTPS недоступен")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="пауза между запросами к порталу, секунды")
    parser.add_argument("--body-coordinates", action="store_true",
                        help="для локальных актов выводить нормы из текста правки")
    parser.add_argument("--strict-coordinates", action="store_true",
                        help="учитывать только правки с указанной нормой")
    parser.add_argument("--keep-all", action="store_true",
                        help="не отбрасывать снимки после тестового окна")
    parser.add_argument("--limit", type=int, default=50,
                        help="максимум документов с портала")
    return parser


def fetch_from_portal(eo_numbers, args, workdir: Path) -> tuple:
    """Загружает акты через pravo_scraper и возвращает карточки и рёбра."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import pravo_scraper

    scheme = "http" if args.http else "https"
    client = pravo_scraper.Client(
        base_url=f"{scheme}://{pravo_scraper.HOST}",
        timeout=30, delay=max(args.delay, pravo_scraper.MIN_DELAY),
        retries=2, max_bytes=64 * pravo_scraper.MIB)
    pravo_scraper.collect(
        client, workdir, eo_numbers=tuple(eo_numbers), limit=args.limit,
        download_pdf=args.download_pdf, resolve=True,
        pdftotext=args.pdftotext, discover=True)
    return load_scraper_output(workdir)


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.out is None:
        parser.error("нужен --out")

    if args.from_scraper:
        cards, edges = load_scraper_output(args.from_scraper)
    elif args.local:
        cards, edges = load_local_corpus(args.local, args.body_coordinates)
    else:
        workdir = args.out / "_scraper"
        if workdir.exists() and any(workdir.iterdir()):
            raise DatasetError("каталог _scraper не пуст; выберите новый --out")
        cards, edges = fetch_from_portal(args.eo_number, args, workdir)

    records = build_records(cards, edges, horizon=args.horizon,
                            max_units=args.max_units,
                            keep_all=args.keep_all,
                            strict_coordinates=args.strict_coordinates)
    if not records:
        raise DatasetError("не удалось построить ни одной записи")
    stats = summarize(records)
    stats["source"] = ("local" if args.local else
                       "scraper" if args.from_scraper else "portal")
    stats["documents"] = len(cards)
    stats["edges"] = len(edges)

    write_jsonl(records, args.out / "records.jsonl")
    if args.parquet:
        write_parquet([{key: record[key] for key in COLUMNS} for record in records],
                      args.out / "records.parquet")
    (args.out / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DatasetError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        sys.exit(2)
