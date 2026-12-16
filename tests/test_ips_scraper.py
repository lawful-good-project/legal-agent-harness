# SPDX-License-Identifier: GPL-3.0-or-later
"""Тесты загрузчика IPS и PDF-писателя (без сети: ответы подставляются)."""

from __future__ import annotations

import base64
import io
import json
import struct
import sys
import zlib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import ips_pdf
import ips_scraper
import pravo_dataset

ND = "102110716"

# Разметка повторяет версию для печати IPS: шапка, вложенный документ Word,
# абзацы p.H/p.T, надстрочные span.W9, пометки span.mark со ссылками k6clnthook.
PRINT_HTML = """<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN"><HTML><HEAD>
<TITLE> Тестовый кодекс </TITLE><style>p.H{font-weight:bold}</style></HEAD>
<body><span>Кодекс Российской Федерации от 18.12.2006 г. № 230-ФЗ ("Российская газета" от 22.12.2006 г., № 289)</span><hr />
<div align='right'><table><tr><td align='right'>По cоcтоянию на 15.12.2026 г.</td></tr></table></div>
<!DOCTYPE html><html><head><title>Complex</title>
<!--[if gte mso 9]><xml><w:WordDocument><w:View>Print</w:View></w:WordDocument></xml><![endif]-->
<style><!-- p.P{text-indent:7ex} --></style></head><body>
<p class="C">РОССИЙСКАЯ ФЕДЕРАЦИЯ</p><p>&nbsp;</p>
<p class="T">Тестовый кодекс</p>
<p class="C"><span class="markx">(В редакции федеральных законов <span class="cmd"></span><a href="k6clnthook://&amp;nd=102118565">от&nbsp;01.12.2007&nbsp;№&nbsp;318-ФЗ</a>, <span class="cmd"></span><a href="k6clnthook://&amp;nd=102171743">от&nbsp;12.03.2014&nbsp;№&nbsp;35-ФЗ</a>)</span></p>
<p class="H">Глава 1. Общие положения</p><p>&nbsp;</p>
<p class="H">Статья 1. Предмет</p>
<p>1.&nbsp;Первый пункт.<span class="mark">&nbsp;(В редакции Федерального закона <span class="cmd"></span><a href="k6clnthook://&amp;nd=102118565">от&nbsp;01.12.2007&nbsp;№&nbsp;318-ФЗ</a>)</span></p>
<p>Второй абзац первого пункта.</p>
<p>2.&nbsp;Второй пункт:</p>
<p>1)&nbsp;подпункт один;</p>
<p><span class="ed">1<span class="W9">1</span>)&nbsp;вставленный подпункт;</span><span class="mark">&nbsp;(Дополнение подпунктом - Федеральный закон <span class="cmd"></span><a href="k6clnthook://&amp;nd=102577263">от&nbsp;26.07.2019&nbsp;№&nbsp;230-ФЗ</a>)</span></p>
<p>3)&nbsp;<span class="mark">(Подпункт утратил силу - Федеральный закон <span class="cmd"></span><a href="k6clnthook://&amp;nd=102171743">от&nbsp;12.03.2014&nbsp;№&nbsp;35-ФЗ</a>)</span></p>
<p class="H">Статья 1<span class="W9">1</span>. Вставленная статья</p>
<p>Знак охраны (&quot;Т&quot;,<img src="?pict.jpg&amp;oid=102110716&amp;edition=48&amp;file=image1.png">) ставится.</p>
<p class="P"><span class="mark">(Статья в редакции Федерального закона</span> <span class="mark"><span class="cmd"></span><a href="k6clnthook://&amp;nd=605714976">от&nbsp;07.07.2025&nbsp;№&nbsp;214-ФЗ</a>)</span></p>
<p class="H">Статья 2. Последняя</p>
<p>Текст последней статьи.</p>
<p class="H">Глава 2. (Статьи 3 - 5)</p>
<p class="I"><span class="mark">(Глава утратила силу&nbsp; - Федеральный закон <span class="cmd"></span><a href="k6clnthook://&amp;nd=102951713">от&nbsp;22.12.2020&nbsp;№&nbsp;456-ФЗ</a>)</span></p>
<p class="I">Президент Российской Федерации В.Путин</p>
<p>Москва, Кремль</p><p>18&nbsp;декабря 2006&nbsp;года</p><p>№&nbsp;230-ФЗ</p>
</body></html>
</BODY></HTML>
"""

ORIGINAL_HTML = (
    PRINT_HTML.split('<p class="H">Статья 1<span')[0].replace(
        "По cоcтоянию на 15.12.2026 г.", "Исходная редакция"
    )
    + """
<p class="H">Статья 2. Последняя</p><p>Текст последней статьи.</p>
<p class="H">Статья 3. Третья</p><p>Текст.</p><p class="H">Статья 4. Четвёртая</p><p>Текст.</p>
<p class="H">Статья 5. Пятая</p><p>Текст.</p>
<p>№&nbsp;230-ФЗ</p></body></html>"""
)

CARD_HTML = """<html><head><title>Тестовый кодекс</title></head><body>
<select name="doc_editions" onchange="x"><option value='0,102110716' >Исходная редакция</option>
<option value='1,102110716'  class='blue'>1 - от 01.12.2007 № 318-ФЗ (изм.)</option>
<option value='2,102110716'  class='blue'>2 - от 12.03.2014 № 35-ФЗ (изм.)(не готова)</option>
<option value='3,102110716'  class='blue'>3 - от 07.07.2025 № 214-ФЗ (изм.)</option></select>
<select id="red1"><option value="0">0</option></select></body></html>"""


def chunk(kind, data):
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def png(color=2, width=2, height=1):
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color]
    raw = b"".join(b"\x00" + bytes(range(width * channels)) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class _Response(io.BytesIO):
    def __init__(self, url, data):
        super().__init__(data)
        self.url = url
        self.headers = {"Content-Length": str(len(data))}

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    """Ответы IPS по подстроке URL; запоминает порядок запросов."""

    def __init__(self, pages):
        self.pages, self.seen = pages, []

    def open(self, request, timeout):
        self.seen.append(request.full_url)
        for key, data in self.pages.items():
            if key in request.full_url:
                return _Response(request.full_url, data)
        raise OSError("нет ответа")


def pages():
    return {
        "robots.txt": b"User-Agent: *\nDisallow:\n",
        "docbody=&nd=": CARD_HTML.encode("cp1251"),
        "rdk=0&": ORIGINAL_HTML.encode("cp1251"),
        "rdk=3&": PRINT_HTML.encode("cp1251"),
        "pict.jpg": png(),
    }


@pytest.fixture(scope="module")
def parsed():
    return ips_scraper.parse_document(PRINT_HTML.encode("cp1251"))


# --- Адреса и клиент ---------------------------------------------------------


def test_parse_ips_url_accepts_only_ips():
    assert ips_scraper.parse_ips_url(
        "http://pravo.gov.ru/proxy/ips/?docbody=&nd=102110716"
    ) == (ND, None)
    assert ips_scraper.parse_ips_url(
        "http://pravo.gov.ru/proxy/ips/?doc_itself=&nd=102110716&page=1&rdk=48"
    ) == (ND, 48)
    for url in (
        "http://publication.pravo.gov.ru/document/0001202212050001",
        "http://pravo.gov.ru/proxy/ips/?docbody=",
        "http://evil.example/proxy/ips/?nd=102110716",
    ):
        with pytest.raises(ips_scraper.ScraperError):
            ips_scraper.parse_ips_url(url)


def test_check_url_and_client_limits():
    ips_scraper.check_url("http://pravo.gov.ru/proxy/ips/?docbody=&nd=1", "http")
    for url in (
        "http://pravo.gov.ru/other",
        "https://pravo.gov.ru/proxy/ips/?x",
        "http://pravo.gov.ru:8080/proxy/ips/?x",
        "http://example.com/proxy/ips/?x",
    ):
        with pytest.raises(ips_scraper.ScraperError):
            ips_scraper.check_url(url, "http")
    with pytest.raises(ips_scraper.ScraperError):
        ips_scraper.IpsClient(base_url="http://example.com")
    with pytest.raises(ips_scraper.ScraperError):
        ips_scraper.IpsClient(delay=0.1)


# --- Карточка и текст --------------------------------------------------------


def test_parse_card_editions():
    card = ips_scraper.parse_card(CARD_HTML.encode("cp1251"))
    assert card["title"] == "Тестовый кодекс"
    assert [e["rdk"] for e in card["editions"]] == [0, 1, 2, 3]
    assert card["editions"][1]["act_date"] == "2007-12-01"
    assert card["editions"][1]["act_number"] == "318-ФЗ"
    assert card["editions"][2]["not_ready"] is True
    chosen = ips_scraper.select_editions(card["editions"], None, False, False)
    assert [rdk for rdk, _ in chosen] == [3]
    chosen = ips_scraper.select_editions(card["editions"], None, True, False)
    assert [rdk for rdk, _ in chosen] == [0, 1, 3]


def test_header_requisites_and_homoglyphs(parsed):
    assert parsed["requisites"]["kind"] == "Кодекс Российской Федерации"
    assert parsed["requisites"]["document_date"] == "2006-12-18"
    assert parsed["requisites"]["number"] == "230-ФЗ"
    assert parsed["requisites"]["publication_date"] == "2006-12-22"
    assert (
        parsed["state"] == "По состоянию на 15.12.2026 г."
    )  # латинские «c» исправлены
    assert parsed["homoglyphs_fixed"] >= 1
    texts = [b["text"] for b in parsed["blocks"]]
    assert not any("Complex" in t or "WordDocument" in t for t in texts)


def test_superscripts_become_dotted_numbers(parsed):
    texts = [b["text"] for b in parsed["blocks"]]
    assert "Статья 1.1. Вставленная статья" in texts
    assert "1.1) вставленный подпункт;" in texts


def test_coordinates_and_predicates(parsed):
    changes = {(c["coordinate"], c["kind"]): c for c in parsed["changes"]}
    point = changes[("абзац 1 пункта 1 статьи 1", "В редакции Федерального закона")]
    assert point["predicate"] == "изложена_в_новой_редакции"
    assert point["act"] == {
        "kind": "Федеральный закон",
        "document_date": "2007-12-01",
        "number": "318-ФЗ",
        "nd": "102118565",
    }
    added = changes[("подпункт 1.1 пункта 2 статьи 1", "Дополнение подпунктом")]
    assert added["predicate"] == "дополнена" and added["act"]["nd"] == "102577263"
    repealed = changes[("подпункт 3 пункта 2 статьи 1", "Подпункт утратил силу")]
    assert repealed["predicate"] == "признана_утратившей_силу"
    # Пометка, разрезанная IPS на два span, склеивается в одну.
    article = changes[("статья 1.1", "Статья в редакции Федерального закона")]
    assert article["act"]["nd"] == "605714976"
    chapter = changes[("глава 2", "Глава утратила силу")]
    assert chapter["level"] == "chapter"
    header = [c for c in parsed["changes"] if c["coordinate"] is None]
    assert {c["act"]["number"] for c in header} == {"318-ФЗ", "35-ФЗ"}


def test_completeness_detects_truncation(parsed):
    assert parsed["completeness"]["complete"] is True
    assert (
        parsed["completeness"]["missing_articles"] == []
    )  # 3–5 в утратившей силу главе
    cut = PRINT_HTML.split('<p class="H">Статья 2')[0]
    broken = ips_scraper.parse_document(cut.encode("cp1251"))["completeness"]
    assert broken["complete"] is False
    assert broken["html_closed"] is False and broken["signature_found"] is False
    gap = PRINT_HTML.replace("Глава 2. (Статьи 3 - 5)", "Глава 2.")
    gap = gap.replace("Статья 2. Последняя", "Статья 4. Последняя")
    assert ips_scraper.parse_document(gap.encode("cp1251"))["completeness"][
        "missing_articles"
    ] == [2, 3]


# --- Полный прогон ------------------------------------------------------------


def run_collect(tmp_path, **kwargs):
    opener = FakeOpener(pages())
    sleeps = []
    client = ips_scraper.IpsClient(opener=opener, sleep=sleeps.append)
    manifest = ips_scraper.collect(tmp_path / "out", ND, client=client, **kwargs)
    return manifest, opener, sleeps


def test_collect_writes_scraper_compatible_output(tmp_path):
    manifest, opener, sleeps = run_collect(tmp_path, rdks=[0, 3])
    out = tmp_path / "out"
    assert manifest["status"] == "completed"
    assert opener.seen[0].endswith("/robots.txt")
    assert all("/proxy/ips/" in url for url in opener.seen[1:])
    assert sleeps and min(sleeps) >= ips_scraper.MIN_DELAY
    latest = json.loads((out / "documents" / f"ips-{ND}-r3.json").read_text("utf-8"))
    assert latest["publication_date"] == "2025-07-07"
    assert (
        latest["needs_expert_approval"] is True and latest["history_complete"] is False
    )
    assert latest["images"] == [
        {"src": "?pict.jpg&oid=102110716&edition=48&file=image1.png", "saved": True}
    ]
    assert (out / "images" / f"ips-{ND}-r3-image1.png").exists()
    assert (
        (out / "text" / f"ips-{ND}-r3.txt")
        .read_text("utf-8")
        .startswith("Кодекс Российской")
    )
    assert (
        out / "documents" / "ips-102171743.json"
    ).exists()  # заглушка изменяющего акта
    for edge in manifest["edges"]:
        assert edge["needs_expert_approval"] is True
        assert edge["evidence"]["kind"] == "consolidated_note"
    relations = {e["relation"] for e in manifest["edges"]}
    assert relations == {"amendment_candidate", "document_history", "structure_change"}
    rows = [
        json.loads(line)
        for line in (out / "norm_changes.jsonl").read_text("utf-8").splitlines()
    ]
    assert rows and all(row["evidence_kind"] == "consolidated_note" for row in rows)

    cards, edges = pravo_dataset.load_scraper_output(out)
    records = pravo_dataset.build_records(cards, edges, keep_all=True, max_units=0)
    assert records
    assert {r["kind"] for r in records} == {"Кодекс"}
    assert {r["level"] for r in records} == {"федеральный"}
    # Правка 318-ФЗ (2007) спроецирована на исходную редакцию (2006): метка положительная.
    original = [
        r for r in records if f"ips-{ND}-r0|" in r["record_id"] and r["will_change"]
    ]
    assert original and original[0]["act_number"] == "318-ФЗ"


def test_collect_marks_partial_and_requires_empty_output(tmp_path):
    truncated = pages()
    truncated["rdk=3&"] = PRINT_HTML.split('<p class="H">Статья 2')[0].encode("cp1251")
    client = ips_scraper.IpsClient(opener=FakeOpener(truncated), sleep=lambda _: None)
    manifest = ips_scraper.collect(tmp_path / "out", ND, client=client)
    assert manifest["status"] == "partial"
    with pytest.raises(ips_scraper.ScraperError):
        ips_scraper.collect(tmp_path / "out", ND, client=client)


def test_cli_offline_mode(tmp_path, capsys):
    html_path = tmp_path / "print.html"
    html_path.write_bytes(PRINT_HTML.encode("cp1251"))
    card_path = tmp_path / "card.html"
    card_path.write_bytes(CARD_HTML.encode("cp1251"))
    code = ips_scraper.main(
        [
            "--from-html",
            str(html_path),
            "--card",
            str(card_path),
            "--nd",
            ND,
            "--rdk",
            "3",
            "--output",
            str(tmp_path / "o"),
        ]
    )
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "completed" and summary["selected_rdk"] == [3]
    html_path.write_bytes(PRINT_HTML.split('<p class="H">Статья 2')[0].encode("cp1251"))
    code = ips_scraper.main(
        ["--from-html", str(html_path), "--nd", ND, "--output", str(tmp_path / "o2")]
    )
    assert code == 3


# --- PDF ----------------------------------------------------------------------


@pytest.mark.parametrize("color", [0, 2, 4, 6])
def test_parse_png(color):
    image = ips_pdf.parse_image(png(color))
    assert (image["width"], image["height"]) == (2, 1)
    assert (image["smask"] is not None) == (color in (4, 6))


def test_parse_image_rejects_unknown():
    with pytest.raises(ips_pdf.PdfError):
        ips_pdf.parse_image(b"GIF89a")


def _font_or_skip():
    try:
        return ips_pdf.find_fonts()
    except ips_pdf.PdfError:
        pytest.skip("в системе нет TrueType-шрифта с кириллицей")


def test_truetype_subset_keeps_used_glyphs(tmp_path):
    regular, _ = _font_or_skip()
    font = ips_pdf.TrueTypeFont(regular)
    assert font.glyph("Ж") != 0
    font.encode("Статья")
    program = font.subset()
    assert program[:4] == b"\x00\x01\x00\x00"
    assert len(program) < len(font.data)
    path = tmp_path / "subset.ttf"  # подмножество читается как обычный TrueType
    path.write_bytes(program)
    assert ips_pdf.TrueTypeFont(path).glyph("С") == font.glyph("С")


def test_collect_builds_pdf(tmp_path):
    _font_or_skip()
    manifest, _, _ = run_collect(tmp_path, rdks=[3], pdf=True)
    pdf_path = tmp_path / "out" / "pdf" / f"ips-{ND}-r3.pdf"
    data = pdf_path.read_bytes()
    assert data.startswith(b"%PDF-1.7") and data.rstrip().endswith(b"%%EOF")
    assert (
        b"/ToUnicode" in data and b"/FontFile2" in data and b"/Subtype /Image" in data
    )
    # Невидимая точка надстрочного номера не должна скрывать остальной текст.
    streams = [
        zlib.decompress(part.split(b"stream\n", 1)[1].rsplit(b"\nendstream", 1)[0])
        for part in data.split(b" obj\n")[1:]
        if b"/FlateDecode" in part.split(b"stream\n", 1)[0]
        and b"/Length1" not in part.split(b"stream\n", 1)[0]
    ]
    content = b"\n".join(s for s in streams if b" Tj ET" in s)
    assert b"3 Tr" in content
    for line in content.splitlines():
        assert b"3 Tr" not in line or (line.startswith(b"q ") and line.endswith(b" Q"))
    info = manifest["pdf"][f"ips-{ND}-r3"]
    assert (
        info["pages"] >= 1
        and info["missing_glyphs"] == []
        and info["missing_images"] == []
    )


def test_image_failure_does_not_abort(tmp_path):
    broken = pages()
    del broken["pict.jpg"]
    client = ips_scraper.IpsClient(opener=FakeOpener(broken), sleep=lambda _: None)
    manifest = ips_scraper.collect(tmp_path / "out", ND, client=client, rdks=[3])
    assert manifest["status"] == "completed"
    record = json.loads(
        (tmp_path / "out" / "documents" / f"ips-{ND}-r3.json").read_text("utf-8")
    )
    assert record["images"][0]["saved"] is False and record["image_errors"]


def test_guess_rdk_from_saved_html():
    card = ips_scraper.parse_card(CARD_HTML.encode("cp1251"))
    latest = ips_scraper.parse_document(PRINT_HTML.encode("cp1251"))
    assert ips_scraper.guess_rdk(latest, card["editions"]) == 48  # из ссылки картинки
    original = ips_scraper.parse_document(ORIGINAL_HTML.encode("cp1251"))
    assert ips_scraper.guess_rdk(original, []) == 0
    latest["images"] = []
    assert ips_scraper.guess_rdk(latest, card["editions"]) == 3
    with pytest.raises(ips_scraper.ScraperError):
        ips_scraper.guess_rdk(latest, [])


# Старые редакции IPS: весь текст в одном <p class="M"> (white-space: pre),
# «N» вместо «№», надстрочные номера через дефис, § без знака в подпараграфах.
OLD_HTML = (
    "<html><body><span>Кодекс Российской Федерации от 18.12.2006 г. № 230-ФЗ "
    '("Российская газета" от 22.12.2006 г., № 289)</span><hr />'
    "<table><tr><td>Изменения на 30.12.2015 г.</td></tr></table>"
    '<html><head><title>Complex</title></head><body><p class="M">\r\n'
    "                       РОССИЙСКАЯ ФЕДЕРАЦИЯ\r\n\r\n"
    '<span class="markx">    (В редакции федеральных законов '
    '<a href="k6clnthook://&amp;nd=102118565">от 01.12.2007 г. N 318-ФЗ</a>;\r\n'
    '       <a href="k6clnthook://&amp;nd=102171743">от 12.03.2014 г. N 35-ФЗ</a>)'
    "</span>\r\n\r\n"
    "     Глава 1. Общие положения\r\n\r\n"
    "     § 1. Основные положения\r\n\r\n"
    "  1. Заявка на выдачу патента, ее изменение\r\n"
    "      и отзыв\r\n\r\n"
    "     Статья 1. Предмет регулирования\r\n"
    "                  настоящего Кодекса\r\n\r\n"
    "     1. Первый   пункт,\r\n"
    'перенесенный на вторую строку.<span class="mark"> (В   редакции\r\n'
    'Федерального закона <a href="k6clnthook://&amp;nd=102171743">'
    "от 12.03.2014 г. N\r\n35-ФЗ</a>)</span>\r\n"
    "     Второй абзац первого пункта.\r\n"
    '     <span class="ed">2. Второй пункт.</span>\r\n'
    '<span class="mark">     (Пункт    дополнен    -    Федеральный    закон\r\n'
    '<a href="k6clnthook://&amp;nd=102171743">от 12.03.2014 г. N 35-ФЗ</a>)</span>\r\n\r\n'
    "     Статья 1-1. Дополнительная статья\r\n\r\n"
    "     Текст статьи.\r\n\r\n\r\n"
    "     Президент Российской Федерации                         В.Путин\r\n"
    "     N 230-ФЗ\r\n"
    "</p></body></html>"
)


def test_old_preformatted_edition():
    parsed = ips_scraper.parse_document(OLD_HTML.encode("cp1251"))
    texts = [(b["kind"], b["text"]) for b in parsed["blocks"]]
    assert ("heading", "Статья 1. Предмет регулирования настоящего Кодекса") in texts
    assert ("paragraph", "1. Первый пункт, перенесенный на вторую строку.") in texts
    assert ("heading", "1. Заявка на выдачу патента, ее изменение и отзыв") in texts
    first = next(b for b in parsed["blocks"] if b["text"].startswith("1. Первый"))
    second = next(b for b in parsed["blocks"] if b["text"].startswith("Второй абзац"))
    assert (first["point"], second["point"], second["paragraph"]) == ("1", "1", 2)
    changes = {
        (c["coordinate"], c["predicate"], c["act"]["number"], c["act"]["nd"])
        for c in parsed["changes"]
    }
    assert changes == {
        (None, "изложена_в_новой_редакции", "318-ФЗ", "102118565"),
        (None, "изложена_в_новой_редакции", "35-ФЗ", "102171743"),
        (
            "абзац 1 пункта 1 статьи 1",
            "изложена_в_новой_редакции",
            "35-ФЗ",
            "102171743",
        ),
        ("пункт 2 статьи 1", "дополнена", "35-ФЗ", "102171743"),
    }
    completeness = parsed["completeness"]
    assert completeness["articles"] == 2
    assert completeness["last_article"] == "1.1"
    assert completeness["signature_found"] and completeness["complete"]


# Пометка с двумя классами («mark mark2») на месте удалённого абзаца.
REPEALED_HTML = (
    "<html><body><span>Федеральный закон от 19.12.2006 г. № 237-ФЗ "
    '("Парламентская газета" от 22.12.2006 г.)</span><hr />'
    "<table><tr><td>По состоянию на 15.12.2026 г.</td></tr></table>"
    '<html><body><p class="H">Статья 1</p>'
    "<p>2) пункт 2 изложить в следующей редакции:</p>"
    "<p>первый абзац;</p>"
    '<p><span class="mark mark2">(Абзац утратил силу&nbsp;- Федеральный закон '
    '<a href="k6clnthook://&amp;nd=102132642">от&nbsp;22.09.2009 &nbsp;№&nbsp;218-ФЗ</a>)'
    "</span></p>"
    "<p>третий абзац;</p>"
    '<p><span class="mark mark3">абзац. (Утратил силу - Федеральный закон '
    '<a href="k6clnthook://&amp;nd=102360437">от 22.10.2014 № 311-ФЗ</a>)</span></p>'
    '<p class="H">Статья 2</p><p>Текст.</p><p>№ 237-ФЗ</p></body></html>'
)


def test_multi_class_notes_and_repealed_paragraphs():
    parsed = ips_scraper.parse_document(REPEALED_HTML.encode("cp1251"))
    changes = [
        (c["coordinate"], c["level"], c["predicate"], c["act"]["nd"])
        for c in parsed["changes"]
    ]
    assert changes == [
        (
            "абзац 3 подпункта 2 статьи 1",
            "paragraph",
            "признана_утратившей_силу",
            "102132642",
        ),
        (
            "абзац 5 подпункта 2 статьи 1",
            "paragraph",
            "признана_утратившей_силу",
            "102360437",
        ),
    ]
    third = next(b for b in parsed["blocks"] if b["text"] == "третий абзац;")
    assert third["paragraph"] == 4


CARD_NOT_READY_HTML = """<html><head><title>Гражданский кодекс</title></head><body>
<select name="doc_editions" onchange="x">
<option value='0,102033239'>Исходная редакция</option>
<option value='1,102033239' class='blue'>1 - от 20.02.1996 № 18-ФЗ (изм.)</option>
<option value='n' class='blue'>51 - от 28.11.2011 № 337-ФЗ (изм.)(не готова)</option>
<option disabled>от 23.12.2003 № 177-ФЗ (не готова)</option>
</select></body></html>"""


def test_card_keeps_not_ready_editions():
    card = ips_scraper.parse_card(CARD_NOT_READY_HTML.encode("cp1251"))
    assert [e["rdk"] for e in card["editions"]] == [0, 1, 51]
    skipped = card["editions"][2]
    assert skipped["nd"] == "102033239"
    assert skipped["not_ready"] is True
    assert skipped["act_date"] == "2011-11-28"
    assert skipped["act_number"] == "337-ФЗ"
    assert [rdk for rdk, _ in ips_scraper.select_editions(card["editions"], None, True, False)] == [0, 1]
    assert [rdk for rdk, _ in ips_scraper.select_editions(card["editions"], None, True, True)] == [0, 1, 51]


# Новая разметка IPS: подстатья «123.7-1» и утратившие силу статьи в пометках.
HYPHEN_ARTICLE_HTML = (
    "<html><body><span>Федеральный закон от 19.12.2006 г. № 237-ФЗ "
    '("Парламентская газета" от 22.12.2006 г.)</span><hr />'
    "<table><tr><td>По состоянию на 15.12.2026 г.</td></tr></table>"
    '<html><body><p class="H">Статья 1. Первая</p><p>Текст.</p>'
    '<p class="H">Статья 1<span class="W9">2-1</span>. Подстатья</p><p>Текст.</p>'
    '<p class="H">Статья 4. Последняя</p><p>Текст.</p>'
    '<p class="I">2. (Статья 2)</p>'
    '<p><span class="mark">(Подпараграф утратил силу - Федеральный закон '
    '<a href="k6clnthook://&amp;nd=102349620">от 05.05.2014 № 99-ФЗ</a>)</span></p>'
    '<p class="I">3. (Статьи 3, 4)</p>'
    '<p><span class="mark">(Подпараграф утратил силу - Федеральный закон '
    '<a href="k6clnthook://&amp;nd=102349620">от 05.05.2014 № 99-ФЗ</a>)</span></p>'
    '<p>№ 237-ФЗ</p></body></html></body></html>'
)


def test_superscript_hyphen_article_and_repealed_mentions():
    parsed = ips_scraper.parse_document(HYPHEN_ARTICLE_HTML.encode("cp1251"))
    heading = next(b for b in parsed["blocks"] if b["text"].startswith("Статья 1.2-1"))
    assert heading["text"] == "Статья 1.2-1. Подстатья"
    assert heading["article"] == "1.2-1"
    completeness = parsed["completeness"]
    assert completeness["last_article"] == "4"
    assert completeness["missing_articles"] == []
    assert completeness["signature_found"] and completeness["complete"]


def test_parse_mhtml_contains_same_document():
    html_b64 = base64.b64encode(PRINT_HTML.encode("cp1251")).decode("ascii")
    mhtml = (
        b"From: <Saved by Blink>\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="----boundary"\r\n\r\n'
        b"------boundary\r\n"
        b"Content-Type: text/html; charset=windows-1251\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + html_b64.encode("ascii")
        + b"\r\n------boundary--\r\n"
    )
    plain = ips_scraper.parse_document(PRINT_HTML.encode("cp1251"))
    parsed = ips_scraper.parse_document(mhtml)
    assert parsed["requisites"] == plain["requisites"]
    assert parsed["blocks"] == plain["blocks"]
    assert parsed["completeness"] == plain["completeness"]


def test_pravo_scraper_entrypoint_uses_ips_offline(tmp_path, capsys):
    import pravo_scraper

    html_b64 = base64.b64encode(PRINT_HTML.encode("cp1251")).decode("ascii")
    mhtml = (
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="----b"\r\n\r\n'
        b"------b\r\n"
        b"Content-Type: text/html; charset=windows-1251\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + html_b64.encode("ascii")
        + b"\r\n------b--\r\n"
    )
    html_path = tmp_path / "print.mht"
    html_path.write_bytes(mhtml)
    card_path = tmp_path / "card.html"
    card_path.write_bytes(CARD_HTML.encode("cp1251"))
    code = pravo_scraper.main(
        [
            "--nd",
            ND,
            "--rdk",
            "3",
            "--from-html",
            str(html_path),
            "--card",
            str(card_path),
            "--no-images",
            "--output",
            str(tmp_path / "out"),
        ]
    )
    assert code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "completed" and summary["nd"] == ND
    assert (tmp_path / "out" / "manifest.json").exists()


def test_pravo_scraper_rejects_mixed_sources(tmp_path):
    import pravo_scraper

    with pytest.raises(SystemExit):
        pravo_scraper.main(
            [
                "--query",
                "Гражданский кодекс",
                "--nd",
                ND,
                "--output",
                str(tmp_path / "out"),
            ]
        )
