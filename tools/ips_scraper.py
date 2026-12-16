# SPDX-License-Identifier: GPL-3.0-or-later
"""Загрузка консолидированных редакций из IPS «Законодательство России».

``pravo.gov.ru/proxy/ips/`` хранит то, чего нет у портала публикаций
(``tools/pravo_scraper.py``): кодексы и акты до ноября 2011 года, реестр
редакций и сводный текст каждой редакции. Документ адресуется номером ``nd``,
редакция — номером ``rdk``.

Что делает инструмент:

* карточка ``?docbody=&nd=…`` → реестр редакций (номер, дата и номер
  изменяющего акта, «не готова»);
* текст ``?docview&page=1&print=1&nd=…&rdk=…`` → блоки с координатами нормы
  (статья, пункт, подпункт, абзац); надстрочные номера (1231¹) сохраняются
  как ``1231.1``; латиница внутри русских слов («По cоcтоянию») исправляется;
* пометки «(В редакции Федерального закона от … № …)», «(Дополнение пунктом
  - …)», «(… утратил силу - …)» → рёбра «изменяющий акт → норма» с ``nd``
  изменяющего акта из гиперссылки;
* проверка полноты: HTML не оборван, статьи идут без пропусков (с учётом
  утративших силу глав), в конце стоит подпись с номером акта;
* необязательно — PDF (``tools/ips_pdf.py``) и картинки из текста.

Результат совместим с выгрузкой ``tools/pravo_scraper.py`` и читается
``tools/pravo_dataset.py --from-scraper``. Пометки консолидированного текста
— не цитата изменяющего акта (docs/EXTRACTION-POLICY.md): в рёбрах они
помечены ``evidence.kind = "consolidated_note"``, ``needs_expert_approval``
всегда ``true``.

Только стандартная библиотека. Сеть — только ``pravo.gov.ru/proxy/ips/``.

Примеры::

    python tools/ips_scraper.py --nd 102110716 --output out/ips_gk4 --pdf
    python tools/ips_scraper.py \\
        --url "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102110716" \\
        --all-editions --output out/ips_gk4_all
    python tools/ips_scraper.py --from-html saved.html --card card.html \\
        --nd 102110716 --rdk 48 --output out/ips_offline --pdf
    python tools/pravo_dataset.py --from-scraper out/ips_gk4 --out out/ips_dataset
"""

from __future__ import annotations

import argparse
import html
import http.client
import json
import math
import re
import sys
import time
from datetime import date, datetime, timezone
from email import message_from_bytes
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ips_pdf

# --- Настройки ---------------------------------------------------------------

HOST = "pravo.gov.ru"
IPS_PATH = "/proxy/ips/"
USER_AGENT = "LegalCourseIpsScraper/1.0"
MIN_DELAY = 0.5
MAX_RETRY_AFTER = 60
MIB = 1024 * 1024
MAX_HTML_BYTES = 32 * MIB
MAX_IMAGE_BYTES = 4 * MIB
MAX_ROBOTS_BYTES = 256 * 1024
ENCODING = "cp1251"

ND = re.compile(r"[0-9]{6,12}\Z")
EVIDENCE_POLICY = (
    "Пометка консолидированного текста IPS — не цитата изменяющего акта; "
    "доказательство нужно брать из самого изменяющего акта "
    "(docs/EXTRACTION-POLICY.md)."
)


class ScraperError(Exception):
    """Ожидаемая ошибка загрузки или формата IPS."""


# --- HTTP-клиент -------------------------------------------------------------


def check_url(url, scheme):
    parsed = urlsplit(url)
    if (
        parsed.scheme != scheme
        or parsed.hostname != HOST
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or not (parsed.path.startswith(IPS_PATH) or parsed.path == "/robots.txt")
    ):
        raise ScraperError(f"Разрешён только {scheme}://{HOST}{IPS_PATH}")


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl, urlsplit(req.full_url).scheme)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class IpsClient:
    """Последовательный клиент IPS: паузы, повторы, лимиты, robots.txt."""

    def __init__(
        self,
        base_url=f"http://{HOST}",
        timeout=60,
        delay=1,
        retries=2,
        opener=None,
        sleep=time.sleep,
        use_proxy=True,
    ):
        if base_url not in (f"https://{HOST}", f"http://{HOST}"):
            raise ScraperError("Неверный адрес IPS")
        if not all(math.isfinite(x) for x in (timeout, delay)):
            raise ScraperError("timeout и delay должны быть конечными числами")
        if timeout <= 0 or delay < MIN_DELAY or not 0 <= retries <= 5:
            raise ScraperError("Неверные ограничения запросов")
        self.base_url, self.timeout, self.delay, self.retries = (
            base_url,
            timeout,
            delay,
            retries,
        )
        self.scheme = urlsplit(base_url).scheme
        handlers = [SameOriginRedirect()]
        if not use_proxy:
            handlers.append(ProxyHandler({}))
        self.opener = opener or build_opener(*handlers)
        self.sleep = sleep
        self.robots = None
        self.requests = 0

    def url(self, query):
        return f"{self.base_url}{IPS_PATH}?{query}"

    def get(self, query, limit=MAX_HTML_BYTES):
        return self._get(self.url(query), limit)

    def _get(self, url, limit):
        check_url(url, self.scheme)
        self._check_robots(url)
        for attempt in range(self.retries + 1):
            if self.requests:
                self.sleep(self.delay)
            self.requests += 1
            try:
                return self._fetch(url, limit)
            except HTTPError as exc:
                wait = self._retry_wait(exc, attempt)
            except (OSError, http.client.HTTPException):
                if attempt == self.retries:
                    raise ScraperError(
                        "Не удалось загрузить страницу IPS: проверьте доступ"
                    ) from None
                wait = 2**attempt
            self.sleep(wait)
        raise AssertionError("Недостижимая ветвь")

    def _check_robots(self, url):
        if url.endswith("/robots.txt"):
            return
        if self.robots is None:
            body = self._get(f"{self.base_url}/robots.txt", MAX_ROBOTS_BYTES)
            robots = RobotFileParser()
            robots.parse(body.decode("utf-8", "replace").splitlines())
            self.robots = robots
        if not self.robots.can_fetch(USER_AGENT, url):
            raise ScraperError("robots.txt запрещает загрузку из IPS")

    def _fetch(self, url, cap):
        request = Request(
            url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
        )
        with self.opener.open(request, timeout=self.timeout) as response:
            check_url(response.geturl(), self.scheme)
            length = response.headers.get("Content-Length")
            if length and int(length) > cap:
                raise ScraperError(f"Ответ IPS превышает лимит {cap} байт")
            body = response.read(cap + 1)
        if len(body) > cap:
            raise ScraperError(f"Ответ IPS превышает лимит {cap} байт")
        if length and len(body) != int(length):
            raise http.client.IncompleteRead(body, int(length) - len(body))
        return body

    def _retry_wait(self, error, attempt):
        temporary = error.code == 429 or 500 <= error.code < 600
        retry_after = error.headers.get("Retry-After", "")
        error.close()
        if not temporary or attempt == self.retries:
            raise ScraperError(f"HTTP {error.code} от IPS") from None
        if not retry_after.isdigit():
            return 2**attempt
        if int(retry_after) > MAX_RETRY_AFTER:
            raise ScraperError(
                f"IPS просит подождать {retry_after} с; сбор остановлен"
            ) from None
        return int(retry_after)


def card_query(nd):
    return f"docbody=&nd={nd}"


def text_query(nd, rdk):
    return f"docview&page=1&print=1&nd={nd}&rdk={rdk}&empire="


def parse_ips_url(url):
    """nd (и rdk, если есть) из ссылки IPS; другие сайты не принимаются."""
    parsed = urlsplit(url.strip())
    if parsed.hostname not in (HOST, f"www.{HOST}") or not parsed.path.startswith(
        IPS_PATH
    ):
        raise ScraperError(f"Ожидалась ссылка {HOST}{IPS_PATH}?…&nd=…")
    query = parse_qs(parsed.query, keep_blank_values=True)
    nd = (query.get("nd") or [""])[0]
    if not ND.fullmatch(nd):
        raise ScraperError("В ссылке нет номера документа nd")
    rdk = (query.get("rdk") or [""])[0]
    return nd, (int(rdk) if rdk.isdigit() else None)


# --- Нормализация текста -----------------------------------------------------

# Латиница, похожая на кириллицу: IPS пишет «По cоcтоянию» латинскими «c».
HOMOGLYPHS = str.maketrans("aceopxyACEHKMOPTXB", "асеорхуАСЕНКМОРТХВ")
WORD = re.compile(r"\w+")


def fix_homoglyphs(text):
    """Латиница → кириллица в словах, где есть обе; возвращает (текст, число слов)."""
    fixed = 0

    def repair(match):
        nonlocal fixed
        word = match.group(0)
        if re.search(r"[а-яё]", word, re.IGNORECASE) and re.search(
            r"[a-z]", word, re.IGNORECASE
        ):
            repaired = word.translate(HOMOGLYPHS)
            if repaired != word:
                fixed += 1
                return repaired
        return word

    return WORD.sub(repair, text), fixed


def squash(text):
    return " ".join(text.replace("\xa0", " ").split())


def ru_date(value):
    day, month, year = (int(x) for x in value.split("."))
    return date(year, month, day).isoformat()


ACT = re.compile(
    r"от\s+(\d{1,2}\.\d{1,2}\.\d{4})\s*(?:г\.?)?\s*(?:№|N)\s*([0-9A-Za-zА-Яа-яЁё\-–/]+)"
)


def decode_markup(raw):
    """HTML/MHTML (cp1251) → текст. MHTML разбирается стандартным email-пакетом."""
    if isinstance(raw, str):
        return raw
    head = raw[:4096].lower()
    if b"mime-version:" in head or b"content-type: multipart/" in head:
        message = message_from_bytes(raw)
        parts = message.walk() if message.is_multipart() else [message]
        for part in parts:
            if part.get_content_type() != "text/html":
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                payload = (part.get_payload() or "").encode(ENCODING, "replace")
            charset = part.get_content_charset() or ENCODING
            try:
                return payload.decode(charset, "replace")
            except LookupError:
                return payload.decode(ENCODING, "replace")
        raise ScraperError("В MHTML не найдена HTML-часть")
    return raw.decode(ENCODING, "replace")


# --- Карточка: реестр редакций ----------------------------------------------

EDITION_OPTION = re.compile(r"<option\b([^>]*)>(.*?)</option>", re.IGNORECASE | re.DOTALL)
EDITION_VALUE = re.compile(r"""value\s*=\s*['"]?([^'"\s>]+)""", re.IGNORECASE)
EDITION_RDK = re.compile(r"^\s*(\d+)\s*[-–—]")


def parse_card(raw):
    """Название и реестр редакций из ``?docbody=``."""
    text = decode_markup(raw)
    title = re.search(r"(?is)<title>(.*?)</title>", text)
    select = re.search(
        r'(?is)<select[^>]*name="doc_editions"[^>]*>(.*?)</select>', text
    )
    options = EDITION_OPTION.findall(select.group(1) if select else "")
    # У «не готовых» редакций value='n', поэтому nd берём из соседних option.
    fallback_nd = None
    for attrs, _ in options:
        found = EDITION_VALUE.search(attrs)
        value = found.group(1) if found else ""
        pair = re.fullmatch(r"(\d+),(\d+)", value)
        if pair:
            fallback_nd = pair.group(2)
            break
    if fallback_nd is None:
        found = re.search(r"[?&]nd=(\d{6,12})", text)
        fallback_nd = found.group(1) if found else None
    editions = []
    for attrs, label in options:
        found = EDITION_VALUE.search(attrs)
        value = found.group(1) if found else ""
        pair = re.fullmatch(r"(\d+),(\d+)", value)
        if pair:
            rdk, nd = pair.group(1), pair.group(2)
        else:
            numbered = EDITION_RDK.match(html.unescape(re.sub(r"<[^>]+>", " ", label)))
            if not numbered or fallback_nd is None:
                # Служебная строка без номера редакции пропускается.
                continue
            rdk, nd = numbered.group(1), fallback_nd
        label = squash(html.unescape(re.sub(r"<[^>]+>", " ", label)))
        act = ACT.search(label)
        editions.append(
            {
                "rdk": int(rdk),
                "nd": nd,
                "label": label,
                "act_date": ru_date(act.group(1)) if act else None,
                "act_number": act.group(2) if act else None,
                "not_ready": "не готова" in label.casefold(),
            }
        )
    return {
        "title": squash(html.unescape(title.group(1))) if title else "",
        "editions": editions,
    }


# --- Текст редакции ----------------------------------------------------------

SKIP_TAGS = {"head", "style", "script", "title", "xml"}
LINK_ND = re.compile(r"nd=(\d{6,12})")


KNOWN_CLASSES = ("markx", "mark", "edx", "ed", "W9")


def _main_class(attrs):
    """«mark mark2» → «mark»: IPS добавляет к классу пометки номер варианта."""
    tokens = (attrs.get("class") or "").split()
    for known in KNOWN_CLASSES:
        if known in tokens:
            return known
    return tokens[0] if tokens else ""


class _PrintParser(HTMLParser):
    """Версия для печати IPS → шапка и абзацы с прогонами текста."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.preamble_span = []
        self.preamble_cell = []
        self.in_cell = False
        self.seen_hr = False
        self.block = None
        self.blocks = []
        self.spans = []
        self.link = None
        self.stray = 0

    # Состояние внутри абзаца
    def _note(self):
        return any(cls in ("mark", "markx") for cls in self.spans)

    def _sup(self):
        return bool(self.spans) and self.spans[-1] == "W9"

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "hr":
            self.seen_hr = True
        elif tag in ("td", "a") and self.block is None:
            self.in_cell = self.in_cell or tag == "td"
            if self.in_cell:
                self.preamble_cell.append(" ")
        elif tag == "p":
            self._close()
            self.block = {
                "cls": _main_class(attrs),
                "runs": [],
                "notes": [],
                "length": 0,
            }
        elif self.block is None:
            return
        elif tag == "span":
            self.spans.append(_main_class(attrs))
            if (
                self.spans[-1] in ("mark", "markx")
                and self.spans.count(self.spans[-1]) == 1
            ):
                notes = self.block["notes"]
                # IPS иногда режет пометку на два span:
                # «(Статья в редакции…» + «от … № …)».
                if notes and notes[-1]["text"].count("(") > notes[-1]["text"].count(
                    ")"
                ):
                    notes[-1]["text"] += " "
                else:
                    notes.append(
                        {"text": "", "links": [], "start": self.block["length"]}
                    )
        elif tag == "a":
            found = LINK_ND.search(attrs.get("href") or "")
            self.link = {"nd": found.group(1) if found else None, "text": ""}
        elif tag == "img":
            self.block["runs"].append({"image": html.unescape(attrs.get("src") or "")})
        elif tag == "br":
            self._text(" ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag in SKIP_TAGS:
            self.skip -= 1

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "td":
            self.in_cell = False
            self.preamble_cell.append(" ")
        elif tag == "p":
            self._close()
        elif self.block is None:
            return
        elif tag == "span" and self.spans:
            closed = self.spans.pop()
            if closed in ("mark", "markx") and not self._note() and self.block["notes"]:
                self.block["notes"][-1]["end"] = self.block["length"]
        elif tag == "a" and self.link is not None:
            if self._note() and self.block["notes"]:
                self.block["notes"][-1]["links"].append(self.link)
            self.link = None

    def handle_data(self, data):
        if self.skip:
            return
        if self.block is None:
            if self.blocks:
                self.stray += bool(data.strip())
            elif self.in_cell:
                self.preamble_cell.append(data)
            elif not self.seen_hr:
                self.preamble_span.append(data)
            return
        self._text(data)

    def _text(self, data):
        note, sup = self._note(), self._sup()
        runs = self.block["runs"]
        if (
            runs
            and "text" in runs[-1]
            and runs[-1]["note"] == note
            and runs[-1]["sup"] == sup
        ):
            runs[-1]["text"] += data
        else:
            runs.append({"text": data, "note": note, "sup": sup})
        self.block["length"] += len(data)
        if note and self.block["notes"]:
            self.block["notes"][-1]["text"] += data
        if self.link is not None:
            self.link["text"] += data

    def _close(self):
        if self.block is not None:
            self.blocks.append(self.block)
        self.block, self.spans, self.link = None, [], None

    def close(self):
        super().close()
        self._close()


def _runs_text(runs, notes=True):
    """Текст абзаца: надстрочная цифра после цифры → «.N» (1231¹ → 1231.1)."""
    out = ""
    for run in runs:
        if "image" in run:
            out += " [рисунок] "
            continue
        if run["note"] and not notes:
            continue
        text = run["text"]
        if run["sup"]:
            piece = squash(text)
            if re.fullmatch(r"\d+(?:-\d+)*", piece) and out.rstrip()[-1:].isdigit():
                out = out.rstrip() + "." + piece
                continue
        out += text
    return squash(out)


# Старые редакции пишут надстрочный номер через дефис: «Статья 1231-1.».
HEAD_ARTICLE = re.compile(r"^Статья\s+(\d+(?:[.-]\d+)*)\s*\.?")
HEAD_CHAPTER = re.compile(r"^Глава\s+(\d+(?:\.\d+)?)\s*\.?")
HEAD_SECTION = re.compile(r"^(?:РАЗДЕЛ|Раздел)\s+([IVXLC]+)\b")
HEAD_PARAGRAPH = re.compile(r"^§\s*(\d+(?:\.\d+)?)\s*\.")
POINT = re.compile(r"^(\d+(?:\.\d+)?)\.(?:\s|$)")
SUBPOINT = re.compile(r"^(\d+(?:\.\d+)?)\)(?:\s|$)")
# Пометка на месте удалённого абзаца: «(Абзац утратил силу - …)»,
# «абзац. (Утратил силу - …)», «(Утратил силу - …)», «(Часть утратила силу …)».
REPEALED_PARAGRAPH = re.compile(
    r"^\(?\s*(?:абзац\b[\s.]*\(?\s*|часть\s+)?утратил\w*\s+силу", re.IGNORECASE
)
REPEALED_RANGE = re.compile(r"\(Статьи\s+(\d+)\s*-\s*(\d+)\)")
REPEALED_ONE = re.compile(r"^\(Статья\s+(\d+(?:[.-]\d+)*)\)$")
REPEALED_LIST = re.compile(r"^\(Статьи\s+([\d\s,.-]+)\)$")


def normalize_article(value):
    """Старая запись «1231-1» → «1231.1»; новая «123.7-1» сохраняется."""
    return value.replace("-", ".") if "." not in value else value

STYLE_BY_CLASS = {
    "H": "heading",
    "T": "title",
    "Z": "title",
    "C": "center",
    "S": "center",
    "I": "left",
    "Y": "left",
}


def coordinate_text(position, level=None):
    """Координата нормы для pravo_dataset.parse_coordinate: «пункт 2 статьи 5»."""
    article, chapter = position.get("article"), position.get("chapter")
    parts = []
    if level == "chapter":
        return f"глава {chapter}" if chapter else None
    if level == "section":
        section = position.get("part")
        if section:
            prefix = (
                f"подпараграф {position['subpart']} параграфа {section}"
                if position.get("subpart")
                else f"параграф {section}"
            )
            return prefix + (f" главы {chapter}" if chapter else "")
        return f"глава {chapter}" if chapter else None
    if level == "title" and article:
        return f"наименование статьи {article}"
    if level not in ("article", "title"):
        if position.get("subpoint") and level != "point":
            if level == "paragraph" and position.get("paragraph"):
                parts.append(
                    f"абзац {position['paragraph']} подпункта {position['subpoint']}"
                )
            else:
                parts.append(f"подпункт {position['subpoint']}")
        elif level == "paragraph" and position.get("paragraph"):
            parts.append(f"абзац {position['paragraph']}")
        if position.get("point"):
            parts.append(("пункта " if parts else "пункт ") + position["point"])
    if article:
        parts.append(("статьи " if parts else "статья ") + article)
    elif chapter and not parts:
        parts.append(f"глава {chapter}")
    return " ".join(parts) or None


NOTE_LEVEL = (
    ("подпараграф", "section"),
    ("параграф", "section"),
    ("наименование", "title"),
    ("подпункт", "subpoint"),
    ("пункт", "point"),
    ("абзац", "paragraph"),
    ("стать", "article"),
    ("глав", "chapter"),
)


def note_predicate(kind):
    low = kind.casefold()
    if low.startswith(("с учетом", "с учётом")):
        return None
    if "утратил" in low:
        return "признана_утратившей_силу"
    if low.startswith("дополнение") or "дополн" in low.split(" - ", 1)[0]:
        return "дополнена"
    if "в редакции" in low:
        return "изложена_в_новой_редакции"
    return "изменена"


def note_level(kind):
    low = kind.casefold()
    if low.startswith("дополнение"):
        low = low.split(" ", 1)[1] if " " in low else ""
    elif low.startswith("в редакции"):
        return "unit"
    for stem, level in NOTE_LEVEL:
        if low.startswith(stem):
            return level
    return "unit"


def act_kind(segment):
    low = segment.casefold()
    if "конституционного суда" in low:
        return "Постановление Конституционного Суда Российской Федерации"
    if "правительства" in low:
        return "Постановление Правительства Российской Федерации"
    if "указ" in low:
        return "Указ Президента Российской Федерации"
    if "федеральн" in low and "конституционн" in low:
        return "Федеральный конституционный закон"
    if "федеральн" in low:
        return "Федеральный закон"
    return "не определён"


def note_kind(group):
    """«Дополнение пунктом - Федеральный закон от …» → «Дополнение пунктом»."""
    if " - " in group:
        return squash(group.split(" - ", 1)[0])
    first = ACT.search(group)
    return squash(group[: first.start()] if first else group)


def parse_notes(note, links):
    """Пометка «(Вид - Федеральный закон от … № …)» → список правок с nd."""
    by_text = {squash(link["text"]): link["nd"] for link in links if link.get("nd")}
    changes = []
    for group in re.findall(r"\(([^()]*)\)", note["text"]) or [note["text"]]:
        group = squash(group)
        if not ACT.search(group):
            continue
        kind = note_kind(group)
        current = "Федеральный закон"
        for segment in group.split(";"):
            guessed = act_kind(segment)
            if guessed != "не определён":
                current = guessed
            for found in ACT.finditer(segment):
                changes.append(
                    {
                        "kind": kind,
                        "predicate": note_predicate(kind),
                        "level": note_level(kind),
                        "act": {
                            "kind": current,
                            "document_date": ru_date(found.group(1)),
                            "number": found.group(2).replace("–", "-"),
                            "nd": by_text.get(squash(found.group(0))),
                        },
                        "quote": "(" + group + ")",
                    }
                )
    return changes


def _indent(text):
    return len(text) - len(text.lstrip(" "))


def _heading_like(line):
    """Строка, после которой отступ ≠ 5 продолжает заголовок, а не абзац."""
    text = line["text"].strip()
    indent = _indent(line["text"])
    return (
        indent != 5
        or HEAD_ARTICLE.match(text)
        or HEAD_CHAPTER.match(text)
        or HEAD_PARAGRAPH.match(text)
    )


def split_preformatted(block):
    """Старые редакции IPS: весь текст в одном ``<p class="M">`` (white-space: pre).

    Новый абзац начинается с отступа в 5 пробелов, перенос строки — с колонки 0;
    продолжения заголовков и центрированных строк имеют другой отступ.
    Пометка ``span.mark``, открывающая строку, — отдельный блок, как в новом
    формате. Пометки привязываются к абзацу по смещению начала span.
    """
    lines, offset = [], 0
    current = {"start": 0, "pieces": [], "raw": ""}
    for run in block["runs"]:
        if "image" in run:
            current["pieces"].append(run)
            continue
        parts = run["text"].split("\n")
        for i, part in enumerate(parts):
            if i:
                lines.append(current)
                offset += 1
                current = {"start": offset, "pieces": [], "raw": ""}
            if part:
                current["pieces"].append(dict(run, text=part))
                current["raw"] += part
                offset += len(part)
    lines.append(current)
    notes = block["notes"]
    paragraphs, para, blank = [], None, True
    for line in lines:
        line["text"] = line["raw"].replace("\r", "").replace("\xa0", " ")
        has_image = any("image" in piece for piece in line["pieces"])
        if not line["text"].strip() and not has_image:
            if para is not None:
                para["blank_after"] = True
            para, blank = None, True
            continue
        indent = _indent(line["text"])
        first = line["start"] + indent
        opens = any(line["start"] <= n["start"] <= first for n in notes)
        inside = any(
            n["start"] < line["start"] < n.get("end", float("inf")) for n in notes
        )
        if (
            para is not None
            and not opens
            and (
                inside
                or indent == 0
                or (_heading_like(para["lines"][0]) and indent != 5)
            )
        ):
            para["lines"].append(line)
            continue
        cls = "P"
        if opens:
            cls = "N"
        elif indent != 5 and POINT.match(line["text"].strip()):
            cls = "T"  # подпараграф «1. Основные положения» внутри §
        elif indent > 5:
            cls = "C"
        para = {"cls": cls, "lines": [line], "blank_before": blank}
        paragraphs.append(para)
        blank = False
    out = []
    for para in paragraphs:
        text = para["lines"][0]["text"].strip()
        if (
            para["cls"] == "P"
            and len(para["lines"]) == 1
            and para["blank_before"]
            and para.get("blank_after")
            and POINT.match(text)
            and not text.endswith((".", ";", ":", ")"))
        ):
            # Заголовок подпараграфа с обычным отступом: «2. Использование …».
            para["cls"] = "T"
        runs = []
        for i, line in enumerate(para["lines"]):
            if i:
                runs.append({"text": " ", "note": False, "sup": False})
            runs.extend(
                dict(p, text=p["text"].replace("\r", "")) if "text" in p else p
                for p in line["pieces"]
            )
        out.append(
            {
                "cls": para["cls"],
                "runs": runs,
                "notes": [],
                "start": para["lines"][0]["start"],
            }
        )
    for note in notes:
        owner = None
        for item in out:
            if item["start"] <= note["start"]:
                owner = item
        if owner is not None:
            owner["notes"].append(note)
    return out


def parse_document(raw):
    """HTML версии для печати → шапка, блоки с координатами, правки, полнота."""
    text = decode_markup(raw)
    replacement_chars = text.count("\ufffd")
    parser = _PrintParser()
    parser.feed(text)
    parser.close()
    homoglyphs = 0
    header, fixed = fix_homoglyphs(squash("".join(parser.preamble_span)))
    homoglyphs += fixed
    state, fixed = fix_homoglyphs(squash("".join(parser.preamble_cell)))
    homoglyphs += fixed
    position = {
        "section": None,
        "chapter": None,
        "part": None,
        "subpart": None,
        "article": None,
        "point": None,
        "subpoint": None,
        "paragraph": 0,
    }
    blocks, changes = [], []
    raw_blocks = []
    for raw_block in parser.blocks:
        if raw_block["cls"] == "M":
            raw_blocks.extend(split_preformatted(raw_block))
        else:
            raw_blocks.append(raw_block)
    for raw_block in raw_blocks:
        for run in raw_block["runs"]:
            if "text" in run:
                run["text"], fixed = fix_homoglyphs(run["text"].replace("\xa0", " "))
                homoglyphs += fixed
        for note in raw_block["notes"]:
            note["text"], _ = fix_homoglyphs(note["text"].replace("\xa0", " "))
        clean = _runs_text(raw_block["runs"], notes=False)
        full = _runs_text(raw_block["runs"], notes=True)
        cls = raw_block["cls"]
        kind = "paragraph"
        slot = False
        if not full:
            kind = "gap"
        elif (
            cls in ("H", "T", "Z")
            or HEAD_ARTICLE.match(clean)
            or HEAD_CHAPTER.match(clean)
        ):
            kind = "heading"
            if cls in ("T", "Z") and (match := POINT.match(clean)) and position["part"]:
                # «1. Основные положения» внутри § — подпараграф.
                position.update(
                    subpart=match.group(1),
                    article=None,
                    point=None,
                    subpoint=None,
                    paragraph=0,
                )
            elif match := HEAD_ARTICLE.match(clean):
                position.update(
                    article=normalize_article(match.group(1)),
                    point=None,
                    subpoint=None,
                    paragraph=0,
                )
            elif match := HEAD_CHAPTER.match(clean):
                position.update(
                    chapter=match.group(1),
                    part=None,
                    subpart=None,
                    article=None,
                    point=None,
                    subpoint=None,
                    paragraph=0,
                )
            elif match := HEAD_SECTION.match(clean):
                position.update(
                    section=match.group(1),
                    chapter=None,
                    part=None,
                    subpart=None,
                    article=None,
                    point=None,
                    subpoint=None,
                    paragraph=0,
                )
            elif match := HEAD_PARAGRAPH.match(clean):
                position.update(
                    part=match.group(1),
                    subpart=None,
                    article=None,
                    point=None,
                    subpoint=None,
                    paragraph=0,
                )
        elif HEAD_SECTION.match(clean) or HEAD_PARAGRAPH.match(clean):
            kind = "heading"
            if match := HEAD_PARAGRAPH.match(clean):
                position.update(
                    part=match.group(1),
                    subpart=None,
                    article=None,
                    point=None,
                    subpoint=None,
                    paragraph=0,
                )
        elif clean and position["article"]:
            if match := POINT.match(clean):
                position.update(point=match.group(1), subpoint=None, paragraph=1)
            elif match := SUBPOINT.match(clean):
                position.update(subpoint=match.group(1), paragraph=1)
            else:
                position["paragraph"] += 1
        elif not clean and full:
            kind = "note"
            if position["article"] and REPEALED_PARAGRAPH.match(full):
                # Пометка стоит на месте удалённого абзаца и сама его занимает.
                position["paragraph"] += 1
                slot = True
        block = {
            "kind": kind,
            "cls": cls,
            "style": "gap"
            if kind == "gap"
            else STYLE_BY_CLASS.get(cls, "heading" if kind == "heading" else "para"),
            "text": clean,
            "full_text": full,
            "article": position["article"],
            "point": position["point"],
            "subpoint": position["subpoint"],
            "paragraph": position["paragraph"] or None,
            "chapter": position["chapter"],
            "runs": raw_block["runs"],
        }
        in_body = bool(position["article"] or position["chapter"])
        for note in raw_block["notes"]:
            for change in parse_notes(note, note["links"]):
                level = change.pop("level")
                if slot and level in ("unit", "paragraph"):
                    level = "paragraph"
                elif level == "unit":
                    level = (
                        (
                            "paragraph"
                            if position["subpoint"] or position["point"]
                            else "article"
                        )
                        if position["article"]
                        else "document"
                    )
                change["level"] = level
                change["coordinate"] = (
                    coordinate_text(position, level)
                    if in_body and level != "document"
                    else None
                )
                change["block_index"] = len(blocks)
                changes.append(change)
        blocks.append(block)
    requisites = parse_requisites(header)
    return {
        "header": header,
        "state": state,
        "requisites": requisites,
        "blocks": blocks,
        "changes": changes,
        "images": sorted(
            {run["image"] for b in blocks for run in b["runs"] if "image" in run}
        ),
        "homoglyphs_fixed": homoglyphs,
        "replacement_chars": replacement_chars,
        "stray_text": parser.stray,
        "completeness": check_completeness(text, blocks, requisites),
    }


REQUISITES = re.compile(
    r"^(?P<kind>.+?)\s+от\s+(?P<date>\d{1,2}\.\d{1,2}\.\d{4})\s*(?:г\.?)?"
    r"\s*№\s*(?P<number>[^\s(,;]+)"
)


def parse_requisites(header):
    """Шапка «Кодекс РФ от 18.12.2006 г. № 230-ФЗ ("Российская газета" от …)»."""
    found = REQUISITES.search(header)
    if not found:
        return {
            "kind": None,
            "document_date": None,
            "number": None,
            "publication_date": None,
            "publication": None,
        }
    published = re.search(r"\((.*)\)", header)
    publication = squash(published.group(1)) if published else None
    first = re.search(r"от\s+(\d{1,2}\.\d{1,2}\.\d{4})", publication or "")
    return {
        "kind": squash(found.group("kind")),
        "document_date": ru_date(found.group("date")),
        "number": found.group("number"),
        "publication_date": ru_date(first.group(1)) if first else None,
        "publication": publication,
    }


def check_completeness(text, blocks, requisites):
    """Признаки обрыва: HTML без конца, пропуски статей, нет подписи."""
    ends_html = text.rstrip().lower().endswith("</html>")
    articles, covered = [], set()
    for block in blocks:
        if block["kind"] == "heading" and (
            match := HEAD_ARTICLE.match(block["text"])
        ):
            article = normalize_article(match.group(1))
            articles.append(article)
            covered.add(int(re.split(r"[.-]", article)[0]))
        candidate = re.sub(r"^\d+(?:\.\d+)?\.\s*", "", block["text"]).strip()
        if match := REPEALED_ONE.match(candidate):
            covered.add(int(re.split(r"[.-]", match.group(1))[0]))
        elif match := REPEALED_LIST.match(candidate):
            covered.update(int(number) for number in re.findall(r"\d+", match.group(1)))
        for start, end in REPEALED_RANGE.findall(block["text"]):
            covered.update(range(int(start), int(end) + 1))
    missing = []
    if covered:
        missing = [n for n in range(min(covered), max(covered) + 1) if n not in covered]
    tail = " ".join(b["text"] for b in blocks if b["text"])[-400:]
    number = requisites.get("number")
    signature = bool(number) and bool(
        re.search(r"(?:№|N)\s*" + re.escape(number) + r"(?!\w)", tail)
    )
    return {
        "html_closed": ends_html,
        "articles": len(articles),
        "first_article": articles[0] if articles else None,
        "last_article": articles[-1] if articles else None,
        "missing_articles": missing[:200],
        "signature_found": signature,
        "complete": ends_html and not missing and (signature or not number),
    }


# --- Сборка результата -------------------------------------------------------


def doc_id(nd, rdk=None):
    return f"ips-{nd}" if rdk is None else f"ips-{nd}-r{rdk}"


def act_id(act):
    if act.get("nd"):
        return doc_id(act["nd"])
    return f"ips-act-{act['document_date']}-{act['number']}"


def snapshot_date(edition, parsed, editions=()):
    """Дата редакции: самая поздняя дата изменяющих актов редакций 1…rdk.

    Номера редакций IPS не упорядочены по датам (редакция 47 — акт от
    23.07.2025, 48 — от 07.07.2025), поэтому дата одной редакции занижала бы
    снимок и давала ложные «будущие» правки.
    """
    if edition and edition.get("act_date"):
        dates = [
            e["act_date"]
            for e in editions
            if e["act_date"] and e["rdk"] <= edition["rdk"]
        ]
        return max(dates + [edition["act_date"]])
    state = re.search(r"(\d{2}\.\d{2}\.\d{4})", parsed["state"])
    if state and "исходная" not in parsed["state"].casefold():
        return ru_date(state.group(1))
    return (
        parsed["requisites"]["publication_date"]
        or parsed["requisites"]["document_date"]
    )


def is_federal(kind):
    low = (kind or "").casefold()
    return "российской федерации" in low or low.startswith(
        ("федеральный", "указ президента")
    )


def build_edition(base_url, nd, rdk, parsed, edition, card_title, editions=()):
    """Карточка редакции в формате pravo_scraper + рёбра + строки norm_changes."""
    req = parsed["requisites"]
    identifier = doc_id(nd, rdk)
    text_url = f"{base_url}{IPS_PATH}?{text_query(nd, rdk)}"
    lines = [line for line in (parsed["header"], parsed["state"]) if line]
    lines += [b["full_text"] for b in parsed["blocks"] if b["full_text"]]
    clean = "\n".join(b["text"] for b in parsed["blocks"] if b["text"])
    authority = (
        "Российская Федерация" if is_federal(req["kind"]) else (req["kind"] or "")
    )
    record = {
        "schema_version": 1,
        "source": "ips",
        "eo_number": identifier,
        "nd": nd,
        "rdk": rdk,
        "edition": edition,
        "source_url": f"{base_url}{IPS_PATH}?{card_query(nd)}",
        "text_url": text_url,
        "title": parsed["header"],
        "name": card_title,
        "number": req["number"],
        "document_date": req["document_date"],
        "publication_date": snapshot_date(edition, parsed, editions),
        "official_publication_date": req["publication_date"],
        "official_publication": req["publication"],
        "state": parsed["state"],
        "document_type": req["kind"],
        "authorities": [authority] if authority else [],
        "text_status": "extracted_html" if clean else "empty",
        "text_method": "ips_html",
        # Текст норм без служебных пометок; полный текст — text/<id>.txt.
        "text_pages": [{"page": 1, "text": clean}] if clean else [],
        # Структура без прогонов и полного текста (он в text/<id>.txt).
        "blocks": [
            {k: v for k, v in b.items() if k not in ("runs", "full_text")}
            for b in parsed["blocks"]
        ],
        "completeness": parsed["completeness"],
        "history_complete": False,
        "needs_expert_approval": True,
        "references": [],
        "amended_by": [],
    }
    target = {
        "document_type": req["kind"],
        "authority": authority,
        "document_date": req["document_date"],
        "number": req["number"],
    }
    edges, rows, acts = [], [], {}
    for change in parsed["changes"]:
        act = change["act"]
        source = act_id(act)
        acts[source] = act
        # Правки глав и параграфов не относятся к одной норме: pravo_dataset
        # иначе применил бы их ко всем статьям документа.
        if change["coordinate"] is None or change["level"] == "document":
            relation = "document_history"
        elif change["level"] in ("chapter", "section"):
            relation = "structure_change"
        else:
            relation = "amendment_candidate" if change["predicate"] else "cites"
        evidence = {
            "kind": "consolidated_note",
            "source_url": text_url,
            "coordinate": f"блок {change['block_index']}",
            "quote": change["quote"],
        }
        edges.append(
            {
                "from_eo_number": source,
                "target": target,
                "relation": relation,
                "predicate": change["predicate"],
                "norm_coordinate": change["coordinate"],
                "note_kind": change["kind"],
                "effective_from": None,
                "effective_to": None,
                "evidence": evidence,
                "resolution": "matched_by_ips_link"
                if act.get("nd")
                else "requisites_only",
                "candidate_eo_numbers": [],
                "target_eo_number": identifier,
                "target_url": text_url,
                "amending_act": dict(
                    act,
                    url=(
                        f"{base_url}{IPS_PATH}?{card_query(act['nd'])}"
                        if act.get("nd")
                        else None
                    ),
                ),
                "needs_expert_approval": True,
            }
        )
        rows.append(
            {
                "norm_id": f"ips/{nd}/" + (change["coordinate"] or "документ"),
                "edition_rdk": rdk,
                "norm_coordinate": change["coordinate"],
                "level": change["level"],
                "predicate": change["predicate"],
                "note_kind": change["kind"],
                "amending_act": edges[-1]["amending_act"],
                "evidence_kind": "consolidated_note",
                "quote": change["quote"],
                "needs_expert_approval": True,
            }
        )
    seen = set()
    for edge in edges:
        if edge["from_eo_number"] not in seen and edge["relation"] != "cites":
            seen.add(edge["from_eo_number"])
            record["amended_by"].append(
                {
                    "eo_number": edge["from_eo_number"],
                    **{
                        k: edge["amending_act"][k]
                        for k in ("kind", "document_date", "number", "nd")
                    },
                }
            )
    return record, edges, rows, lines, acts


def act_card(base_url, identifier, act):
    """Заглушка изменяющего акта: реквизиты без текста (дата для pravo_dataset)."""
    return {
        "schema_version": 1,
        "source": "ips",
        "stub": True,
        "eo_number": identifier,
        "nd": act.get("nd"),
        "source_url": (
            f"{base_url}{IPS_PATH}?{card_query(act['nd'])}" if act.get("nd") else None
        ),
        "title": f"{act['kind']} от {act['document_date']} № {act['number']}",
        "name": "",
        "number": act["number"],
        "document_date": act["document_date"],
        "publication_date": None,
        "document_type": act["kind"],
        "authorities": ["Российская Федерация"] if is_federal(act["kind"]) else [],
        "text_status": "not_requested",
        "text_pages": [],
        "history_complete": False,
        "needs_expert_approval": True,
        "references": [],
        "amended_by": [],
    }


def project_history(snapshots, edges):
    """Правки из пометок последней редакции — на более ранние скачанные редакции.

    У ранней редакции нет пометок о будущих изменениях, поэтому без проекции
    pravo_dataset не увидел бы ни одной положительной метки. Координата берётся
    из последней редакции; при перенумерации норм она приблизительна.
    """
    if len(snapshots) < 2:
        return []
    latest = max(snapshots, key=lambda key: snapshots[key][0])
    projected = []
    for identifier, (rdk, snapshot) in snapshots.items():
        if identifier == latest or not snapshot:
            continue
        for edge in edges:
            if (
                edge["target_eo_number"] != latest
                or edge["relation"] != "amendment_candidate"
                or edge["amending_act"]["document_date"] <= snapshot
            ):
                continue
            evidence = dict(edge["evidence"], projected_from=latest)
            projected.append(
                dict(
                    edge,
                    target_eo_number=identifier,
                    evidence=evidence,
                    resolution="projected_from_latest_edition",
                )
            )
    return projected


def pdf_blocks(parsed):
    """Блоки для ips_pdf: шапка, затем абзацы; пустые строки схлопываются."""
    blocks = []
    if parsed["header"]:
        blocks.append({"style": "meta", "runs": [{"text": parsed["header"]}]})
    if parsed["state"]:
        blocks.append({"style": "meta", "runs": [{"text": parsed["state"]}]})
    blocks.append({"style": "gap", "runs": []})
    previous_gap = True
    for block in parsed["blocks"]:
        if block["style"] == "gap":
            if not previous_gap:
                blocks.append({"style": "gap", "runs": []})
            previous_gap = True
            continue
        previous_gap = False
        runs = [
            run if "image" in run else dict(run, text=run["text"].replace("\xa0", " "))
            for run in block["runs"]
        ]
        blocks.append({"style": block["style"], "runs": runs})
    return blocks


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def prepare_output(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ScraperError(
            "Каталог результата должен быть пустым; выберите новый --output"
        )
    return output


def image_name(src):
    query = parse_qs(urlsplit(src).query or src.lstrip("?"), keep_blank_values=True)
    name = (query.get("file") or ["image"])[0]
    return re.sub(r"[^A-Za-z0-9._-]", "_", name) or "image"


def guess_rdk(parsed, editions):
    """Номер редакции сохранённого HTML: из ссылок картинок, иначе по шапке."""
    for src in parsed["images"]:
        found = re.search(r"edition=(\d+)", src)
        if found:
            return int(found.group(1))
    state = parsed["state"].casefold()
    if "исходная" in state:
        return 0
    ready = [e["rdk"] for e in editions if not e["not_ready"]]
    if "по состоянию" in state and ready:
        return max(ready)
    raise ScraperError(
        "Не удалось определить редакцию сохранённого HTML; укажите --rdk"
    )


def select_editions(editions, rdks, all_editions, include_not_ready):
    known = {e["rdk"]: e for e in editions}
    if rdks:
        return [(rdk, known.get(rdk)) for rdk in rdks]
    ready = [e for e in editions if include_not_ready or not e["not_ready"]]
    if all_editions:
        return [(e["rdk"], e) for e in ready]
    if not ready:
        return [(0, known.get(0))]
    latest = max(ready, key=lambda e: e["rdk"])
    return [(latest["rdk"], latest)]


def collect(
    output,
    nd,
    *,
    client=None,
    base_url=f"http://{HOST}",
    rdks=None,
    all_editions=False,
    include_not_ready=False,
    images=True,
    pdf=False,
    font=None,
    font_bold=None,
    offline_html=None,
    offline_card=None,
    offline_images=None,
):
    """Загружает (или читает сохранённые) редакции и пишет выгрузку."""
    output = prepare_output(output)
    started = datetime.now(timezone.utc).isoformat()
    manifest = {
        "schema_version": 1,
        "source": "ips",
        "source_url": f"{base_url}{IPS_PATH}",
        "tool": "tools/ips_scraper.py",
        "started_at": started,
        "status": "running",
        "nd": nd,
        "mode": "offline" if offline_html else "network",
        "requested_rdk": list(rdks or []),
        "documents": [],
        "edges": [],
        "listing_complete": True,
        "history_complete": False,
        "needs_expert_approval": True,
        "evidence_policy": EVIDENCE_POLICY,
    }
    manifest_path = output / "manifest.json"
    write_json(manifest_path, manifest)
    try:
        if offline_card is not None:
            card_raw = offline_card
        elif client is not None:
            card_raw = client.get(card_query(nd))
            (output / "raw").mkdir(parents=True, exist_ok=True)
            (output / "raw" / f"{doc_id(nd)}-card.html").write_bytes(card_raw)
        else:
            card_raw = None
        card = parse_card(card_raw) if card_raw else {"title": "", "editions": []}
        if card_raw and not card["editions"] and not card["title"]:
            raise ScraperError(f"IPS не вернул карточку документа nd={nd}")
        manifest["title"] = card["title"]
        manifest["editions"] = card["editions"]
        if offline_html is not None:
            chosen = [((rdks or [None])[0], None)]
            if chosen[0][0] is not None:
                chosen = [
                    (
                        chosen[0][0],
                        {e["rdk"]: e for e in card["editions"]}.get(chosen[0][0]),
                    )
                ]
        else:
            chosen = select_editions(
                card["editions"], rdks, all_editions, include_not_ready
            )
        manifest["selected_rdk"] = [rdk for rdk, _ in chosen]
        changes_rows, all_edges, acts, completeness, pdfs = [], [], {}, {}, {}
        snapshots = {}  # id редакции → (rdk, дата снимка)
        homoglyphs = 0
        for rdk, edition in chosen:
            if offline_html is not None:
                raw = offline_html
            else:
                raw = client.get(text_query(nd, rdk))
                (output / "raw" / f"{doc_id(nd, rdk)}.html").write_bytes(raw)
            parsed = parse_document(raw)
            if rdk is None:
                rdk = guess_rdk(parsed, card["editions"])
                edition = {e["rdk"]: e for e in card["editions"]}.get(rdk)
                manifest["selected_rdk"] = [rdk]
            homoglyphs += parsed["homoglyphs_fixed"]
            record, edges, rows, lines, edition_acts = build_edition(
                base_url, nd, rdk, parsed, edition, card["title"], card["editions"]
            )
            acts.update(edition_acts)
            identifier = record["eo_number"]
            pictures, image_errors = {}, []
            for src in parsed["images"]:
                data = None
                if offline_images and image_name(src) in offline_images:
                    data = offline_images[image_name(src)]
                elif images and client is not None and src.startswith("?"):
                    try:
                        data = client.get(src[1:], limit=MAX_IMAGE_BYTES)
                    except ScraperError as error:
                        # Картинка не должна обрывать сбор текста редакции.
                        image_errors.append({"src": src, "error": str(error)})
                if data:
                    path = output / "images" / f"{identifier}-{image_name(src)}"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    pictures[src] = data
            record["images"] = [
                {"src": src, "saved": src in pictures} for src in parsed["images"]
            ]
            record["image_errors"] = image_errors
            text_path = output / "text" / f"{identifier}.txt"
            text_path.parent.mkdir(parents=True, exist_ok=True)
            text_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            if pdf:
                pdf_path = output / "pdf" / f"{identifier}.pdf"
                pdf_path.parent.mkdir(parents=True, exist_ok=True)
                title = card["title"] or parsed["header"] or identifier
                footer = f"{title} · IPS nd={nd} rdk={rdk}"
                pdfs[identifier] = ips_pdf.render_pdf(
                    pdf_blocks(parsed),
                    pdf_path,
                    title=title,
                    footer=footer,
                    images=pictures,
                    font=font,
                    font_bold=font_bold,
                )
                record["pdf"] = {"path": f"pdf/{identifier}.pdf", **pdfs[identifier]}
            completeness[identifier] = parsed["completeness"]
            snapshots[identifier] = (rdk, record["publication_date"])
            write_json(output / "documents" / f"{identifier}.json", record)
            manifest["documents"].append(identifier)
            all_edges += edges
            changes_rows += rows
        all_edges += project_history(snapshots, all_edges)
        for identifier, act in sorted(acts.items()):
            write_json(
                output / "documents" / f"{identifier}.json",
                act_card(base_url, identifier, act),
            )
        with (output / "norm_changes.jsonl").open("w", encoding="utf-8") as stream:
            for row in changes_rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        complete = all(c["complete"] for c in completeness.values())
        manifest.update(
            {
                "status": "completed" if complete else "partial",
                "edges": all_edges,
                "documents_count": len(manifest["documents"]),
                "amending_acts_count": len(acts),
                "norm_changes_count": len(changes_rows),
                "completeness": completeness,
                "homoglyphs_fixed": homoglyphs,
                "pdf": pdfs,
                "requests": client.requests if client else 0,
                "finished_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    except Exception:
        manifest.update(
            {"status": "failed", "error": "Сбор не завершён; результат частичный"}
        )
        write_json(manifest_path, manifest)
        raise
    write_json(manifest_path, manifest)
    return manifest


# --- Командная строка --------------------------------------------------------


def build_parser():
    parser = argparse.ArgumentParser(
        description="Консолидированные редакции из IPS pravo.gov.ru/proxy/ips/ "
        "(кодексы, акты до 2011 г., реестр редакций)"
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--nd", help="номер документа IPS (параметр nd)")
    source.add_argument(
        "--url", help="ссылка IPS вида http://pravo.gov.ru/proxy/ips/?docbody=&nd=…"
    )
    parser.add_argument(
        "--from-html",
        type=Path,
        help=(
            "офлайн: сохранённая версия для печати (?docview…print=1), "
            "HTML или MHTML, cp1251"
        ),
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="новый пустой каталог"
    )
    parser.add_argument(
        "--rdk",
        type=int,
        action="append",
        help="номер редакции; можно повторить (по умолчанию последняя готовая)",
    )
    parser.add_argument(
        "--all-editions", action="store_true", help="все готовые редакции"
    )
    parser.add_argument(
        "--include-not-ready",
        action="store_true",
        help="включать редакции с пометкой «не готова»",
    )
    parser.add_argument(
        "--card", type=Path, help="офлайн: сохранённая карточка ?docbody="
    )
    parser.add_argument(
        "--images-dir",
        type=Path,
        help="офлайн: каталог с картинками (имена как в file=… ссылки)",
    )
    parser.add_argument(
        "--no-images", action="store_true", help="не загружать картинки"
    )
    parser.add_argument(
        "--pdf", action="store_true", help="собрать PDF каждой редакции"
    )
    parser.add_argument("--font", help="TrueType-шрифт с кириллицей для PDF (.ttf)")
    parser.add_argument("--font-bold", help="жирный TrueType-шрифт для заголовков")
    parser.add_argument(
        "--https",
        action="store_true",
        help="HTTPS вместо HTTP (IPS по HTTPS часто недоступен)",
    )
    parser.add_argument("--no-proxy", action="store_true", help="без системного прокси")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument(
        "--delay",
        type=float,
        default=1,
        help=f"пауза между запросами, не меньше {MIN_DELAY} с",
    )
    parser.add_argument("--retries", type=int, choices=range(6), default=2)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.delay < MIN_DELAY:
        parser.error(f"delay должен быть не меньше {MIN_DELAY} секунды")
    if args.rdk and args.all_editions:
        parser.error("--rdk и --all-editions несовместимы")
    if args.rdk and any(value < 0 for value in args.rdk):
        parser.error("rdk должен быть неотрицательным")
    if not (args.nd or args.url or args.from_html):
        parser.error("нужен --nd, --url или --from-html")
    nd = args.nd
    rdks = args.rdk
    try:
        if args.url:
            nd, url_rdk = parse_ips_url(args.url)
            if url_rdk is not None and not rdks and not args.all_editions:
                rdks = [url_rdk]
        if args.from_html:
            if not nd and args.card:
                editions = parse_card(args.card.read_bytes())["editions"]
                nd = editions[0]["nd"] if editions else None
            if not nd:
                # Ссылки k6clnthook ведут на изменяющие акты, а не на документ.
                page = decode_markup(args.from_html.read_bytes())
                page = re.sub(r"k6clnthook://[^\"'>]*", "", page)
                found = re.search(r"nd=(\d{6,12})", page)
                nd = found.group(1) if found else None
            if not nd or not ND.fullmatch(nd):
                parser.error("для --from-html укажите --nd")
        elif not ND.fullmatch(nd or ""):
            parser.error("nd должен состоять из 6–12 цифр")
        if args.from_html and (args.all_editions or (rdks and len(rdks) > 1)):
            parser.error("--from-html обрабатывает одну редакцию")
        base_url = f"{'https' if args.https else 'http'}://{HOST}"
        client = None
        if not args.from_html:
            client = IpsClient(
                base_url=base_url,
                timeout=args.timeout,
                delay=args.delay,
                retries=args.retries,
                use_proxy=not args.no_proxy,
            )
        offline_images = None
        if args.images_dir:
            offline_images = {
                p.name: p.read_bytes() for p in args.images_dir.iterdir() if p.is_file()
            }
        manifest = collect(
            args.output,
            nd,
            client=client,
            base_url=base_url,
            rdks=rdks,
            all_editions=args.all_editions,
            include_not_ready=args.include_not_ready,
            images=not args.no_images,
            pdf=args.pdf,
            font=args.font,
            font_bold=args.font_bold,
            offline_html=args.from_html.read_bytes() if args.from_html else None,
            offline_card=args.card.read_bytes() if args.card else None,
            offline_images=offline_images,
        )
    except (ScraperError, ips_pdf.PdfError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"Ошибка файла или формата IPS: {type(exc).__name__}", file=sys.stderr)
        return 1
    summary = {
        "status": manifest["status"],
        "nd": manifest["nd"],
        "selected_rdk": manifest["selected_rdk"],
        "documents_count": manifest["documents_count"],
        "amending_acts_count": manifest["amending_acts_count"],
        "norm_changes_count": manifest["norm_changes_count"],
        "completeness": {k: v["complete"] for k, v in manifest["completeness"].items()},
        "pdf_pages": {k: v["pages"] for k, v in manifest["pdf"].items()},
        "history_complete": False,
        "needs_expert_approval": True,
    }
    print(json.dumps(summary, ensure_ascii=False))
    if manifest["status"] == "partial":
        print(
            "Внимание: выгрузка неполная — см. completeness в manifest.json",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
