"""Локальный корпус: обход каталогов и извлечение текста. Сеть не используется."""

from __future__ import annotations

import io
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


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_text_from_unicode_bom(encoding):
    text = "Статья 1.\nПункт 2"
    data = ("\ufeff" + text).encode(encoding)
    assert text_from_bytes("act.txt", data) == text


def test_text_from_cp1251_txt():
    data = "Статья 1259. Охрана".encode("cp1251")
    assert "Статья 1259" in text_from_bytes("act.txt", data)


def test_text_from_html_removes_scripts():
    data = "<html><script>bad()</script><p>Статья 1259</p></html>".encode("utf-8")
    text = text_from_bytes("act.html", data)
    assert "Статья 1259" in text
    assert "bad()" not in text


def _docx(xml):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return buffer.getvalue()


def test_text_from_docx_preserves_split_words_and_layout():
    xml = """
    <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
      <w:body>
        <w:p>
          <w:r><w:t>Статья 12</w:t></w:r>
          <w:r><w:rPr><w:b/></w:rPr><w:t>59</w:t></w:r>
        </w:p>
        <w:p><w:r><w:t>А</w:t><w:tab/><w:t>Б</w:t><w:br/>
          <w:t xml:space="preserve"> В &amp; Г</w:t></w:r></w:p>
      </w:body>
    </w:document>
    """
    assert text_from_bytes("act.docx", _docx(xml)).splitlines() == [
        "Статья 1259", "А\tБ", " В & Г",
    ]


def test_docx_with_invalid_xml_raises_document_error():
    with pytest.raises(DocumentError, match="DOCX"):
        text_from_bytes("act.docx", _docx("<document>"))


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