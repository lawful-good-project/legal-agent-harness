"""Извлечение поправок из HTML с разным форматированием."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from legal_agent_harness import load_cases, text_from_bytes  # noqa: E402
from legal_agent_harness.validation_app import extract_graph  # noqa: E402


@pytest.mark.parametrize(
    "markup",
    [
        "<p>{a}</p><p>{b}</p>",
        "<div><p>{a}</p></div>\n<div>{b}</div>",
        "<ol><li>{a}<li>{b}</ol>",
        "{a}<BR/>{b}",
        "<pre>{a}\n{b}</pre>",
        "<html>{a}\n{b}</html>",
    ],
)
def test_html_keeps_separate_amendments(markup):
    lines = ["Статью 1259 изменить.", "Статью 1260 исключить."]
    data = markup.format(a=lines[0], b=lines[1]).encode()
    graph = extract_graph("акт.htm", data)
    assert [edge["evidence"] for edge in graph["edges"]] == lines
    assert [edge["to"] for edge in graph["edges"]] == ["norm:1259", "norm:1260"]
    assert [edge["coordinate"] for edge in graph["edges"]] == ["строка 1", "строка 2"]


def test_inline_markup_does_not_break_article_or_predicate():
    data = (
        '<p>Статью 12<b title="x > y">59</b>\n'
        '   допол<span>нить</span> пунктом 4.</p>'
    ).encode("cp1251")
    graph = extract_graph("акт.HTML", data)
    edge, = graph["edges"]
    assert edge["to"] == "norm:1259"
    assert edge["relation"] == "дополнена"
    assert edge["evidence"] == "Статью 1259 дополнить пунктом 4."


def test_footnote_is_not_part_of_the_article_number():
    data = '<p>Статью 1259<sup><a href="#n">1</a></sup> исключить.</p>'.encode()
    graph = extract_graph("акт.html", data)
    assert graph["edges"][0]["to"] == "norm:1259"


def test_html_ignores_metadata_and_decodes_entities_once():
    data = (
        "<head><title>Статью 1 исключить.</title><style>Статья 2</style></head>"
        "<script>Статья 3</script><!-- Статья 4 -->"
        "<template><p>Статья 5</p></template>"
        "<p>А &amp; Б &amp;lt; &lt;пример&gt;</p>"
    ).encode()
    assert text_from_bytes("акт.html", data) == "А & Б &lt; <пример>"


def test_extract_documents_exports_both_table_rows(tmp_path):
    source = tmp_path / "act.html"
    source.write_text(
        "<table><tr><td>Статью 12<b>59</b></td><td>изменить.</td></tr>"
        "<tr><td>Статью 1260</td><td>исключить.</td></tr></table>",
        encoding="utf-8",
    )
    out = tmp_path / "cases.jsonl"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "run_harness.py"),
            "extract-documents",
            "--paths",
            str(source),
            "--cases",
            str(out),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["edges"] == 2
    cases = load_cases(str(out))
    assert [(c["expected"]["norm_id"], c["expected"]["predicate"]) for c in cases] == [
        ("document/article/1259", "изменена"),
        ("document/article/1260", "исключена"),
    ]
