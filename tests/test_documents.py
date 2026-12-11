"""Локальный корпус: обход каталогов и извлечение текста. Сеть не используется."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from legal_agent_harness.documents import (  # noqa: E402
    DocumentError,
    discover_documents,
    load_document,
    text_from_bytes,
)
from legal_agent_harness.validation_app import _date  # noqa: E402


def test_discover_documents_recurses_and_skips_hidden(tmp_path):
    (tmp_path / "top.txt").write_text("top", encoding="utf-8")
    nested = tmp_path / "sub" / "deeper"
    nested.mkdir(parents=True)
    (nested / "act.md").write_text("act", encoding="utf-8")
    hidden = tmp_path / ".git"
    hidden.mkdir()
    (hidden / "secret.txt").write_text("secret", encoding="utf-8")
    (tmp_path / "ignore.exe").write_bytes(b"MZ")

    found = discover_documents([str(tmp_path)])
    relative = sorted(ref.relative_path.as_posix() for ref in found)
    assert relative == ["sub/deeper/act.md", "top.txt"]
    assert all(ref.root == tmp_path.resolve() for ref in found)


def test_discover_documents_without_recursion(tmp_path):
    (tmp_path / "top.txt").write_text("top", encoding="utf-8")
    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "deep.txt").write_text("deep", encoding="utf-8")

    found = discover_documents([str(tmp_path)], recursive=False)
    assert [ref.filename for ref in found] == ["top.txt"]


def test_discover_documents_accepts_listed_roots_and_deduplicates(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "a.txt").write_text("a", encoding="utf-8")
    (second / "b.txt").write_text("b", encoding="utf-8")
    (second / "nested").mkdir()
    (second / "nested" / "c.txt").write_text("c", encoding="utf-8")

    found = discover_documents([str(first), str(second), str(second / "nested")])
    names = [ref.relative_path.as_posix() for ref in found]
    assert names == ["a.txt", "b.txt", "nested/c.txt"]


def test_discover_documents_rejects_unknown_explicit_file(tmp_path):
    executable = tmp_path / "act.exe"
    executable.write_bytes(b"MZ")
    with pytest.raises(DocumentError, match="не поддерживается"):
        discover_documents([str(executable)])


def test_discover_documents_rejects_missing_path(tmp_path):
    with pytest.raises(DocumentError, match="не найден"):
        discover_documents([str(tmp_path / "missing")])


def test_text_from_cp1251_txt():
    data = "Статья 1259. Охрана".encode("cp1251")
    assert "Статья 1259" in text_from_bytes("act.txt", data)


def test_text_from_html_removes_scripts():
    data = "<html><script>bad()</script><p>Статья 1259</p></html>".encode("utf-8")
    text = text_from_bytes("act.html", data)
    assert "Статья 1259" in text
    assert "bad()" not in text


def test_text_from_docx_keeps_paragraphs():
    xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Статья 1259</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Пункт 1</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml)
    text = text_from_bytes("act.docx", buffer.getvalue())
    assert "Статья 1259" in text
    assert "Пункт 1" in text
    assert "\n" in text


def test_text_from_rtf_handles_unicode_escapes():
    data = b"{\\rtf1 \\u1055?\\u1088?\\u1080?\\u1074?\\u1077?\\u1090?}"
    text = text_from_bytes("act.rtf", data)
    assert "Привет" in text


def test_load_document_keeps_hash_and_relative_path(tmp_path):
    path = tmp_path / "act.txt"
    path.write_text("Статья 1259", encoding="utf-8")
    (ref,) = discover_documents([str(tmp_path)])
    document = load_document(ref)
    assert document.sha256 == ref.sha256()
    assert document.text == "Статья 1259"
    assert document.relative_path.as_posix() == "act.txt"
    assert document.text_stats["characters"] > 0

def _run_harness(*args):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_harness.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        ("редакция 2017-13-01, вступает в силу 2017-10-01", "2017-10-01"),
        ("редакция 2017-02-30", None),
        ("с 2017.07 года", "2017-07"),
    ],
)
def test_date_skips_nonexistent_dates(text, expected):
    assert _date(text) == expected


def test_extract_documents_skips_bad_document_and_keeps_others(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "good.txt").write_text("Статью 10 изложить в новой редакции.", encoding="utf-8")
    # До исправления _date возвращал 2017-13-01, build_cases падал вне try,
    # и команда завершалась с ошибкой, теряя кейсы из good.txt.
    (corpus / "bad.txt").write_text("Изложить статью 10, ред. 2017-13-01", encoding="utf-8")
    cases_path = tmp_path / "cases.jsonl"

    result = _run_harness(
        "extract-documents", "--paths", str(corpus), "--cases", str(cases_path)
    )

    assert result.returncode == 0, result.stderr
    summaries = json.loads(result.stdout)
    assert sorted(item["path"] for item in summaries) == ["bad.txt", "good.txt"]
    lines = cases_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


def test_extract_documents_skips_document_with_invalid_case(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    import run_harness
    from legal_agent_harness import CaseValidationError

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a.txt").write_text("Статью 10 изложить в новой редакции.", encoding="utf-8")
    (corpus / "b.txt").write_text("Статью 11 изложить в новой редакции.", encoding="utf-8")
    real_build_cases = run_harness.build_cases

    def flaky_build_cases(graph):
        if graph["document"]["filename"] == "b.txt":
            raise CaseValidationError("records[0]: некорректная запись")
        return real_build_cases(graph)

    monkeypatch.setattr(run_harness, "build_cases", flaky_build_cases)
    out = tmp_path / "out"
    cases_path = tmp_path / "cases.jsonl"
    code = run_harness.main(
        ["extract-documents", "--paths", str(corpus), "--out", str(out),
         "--cases", str(cases_path)]
    )

    assert code == 0
    assert len(cases_path.read_text(encoding="utf-8").splitlines()) == 1
    # Граф пропущенного документа не записывается.
    assert len(list((out / "graphs").iterdir())) == 1
