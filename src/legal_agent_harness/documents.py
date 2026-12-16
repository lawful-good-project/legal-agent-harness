"""Локальный корпус НПА: поиск файлов и извлечение текста.

Модуль работает офлайн и использует только стандартную библиотеку. Он нужен,
чтобы агент мог обрабатывать уже скачанные акты в одном каталоге, во всех его
субдиректориях или в нескольких перечисленных каталогах, не загружая файлы
заново через веб-форму.

Поддерживаются те же форматы, что и в форме экспертной проверки:
PDF, TXT, MD, CSV, XML, HTML, DOCX и RTF. Для PDF с текстовым слоем
используется pypdf, если он установлен; без него остаётся резервное
извлечение читаемых строк (OCR не выполняется).
"""

from __future__ import annotations

import codecs
import hashlib
import html
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

SUPPORTED_EXTENSIONS = (
    ".pdf",
    ".txt",
    ".md",
    ".csv",
    ".xml",
    ".html",
    ".htm",
    ".docx",
    ".rtf",
)

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024


class DocumentError(ValueError):
    """Файл не найден, не поддерживается или превышает лимит."""


def _normalize_extensions(extensions: Optional[Iterable[str]]) -> Tuple[str, ...]:
    if extensions is None:
        return SUPPORTED_EXTENSIONS
    normalized = []
    for extension in extensions:
        value = str(extension).strip().lower()
        if not value:
            continue
        if not value.startswith("."):
            value = "." + value
        normalized.append(value)
    if not normalized:
        raise DocumentError("список поддерживаемых расширений пуст")
    return tuple(dict.fromkeys(normalized))


def _is_hidden(name: str) -> bool:
    return name.startswith(".")


def discover_documents(
    paths: Sequence[str],
    recursive: bool = True,
    extensions: Optional[Iterable[str]] = None,
) -> List["DocumentRef"]:
    """Находит документы в файлах и каталогах.

    recursive=True обходит все субдиректории. Скрытые каталоги (.git и
    подобные) пропускаются. Порядок результата детерминирован: сортировка по
    полному пути без учёта регистра. Повторяющиеся пути удаляются.
    """
    allowed = _normalize_extensions(extensions)
    if not paths:
        raise DocumentError("не указан ни один путь к документам")

    references: List[DocumentRef] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.exists():
            raise DocumentError(f"путь не найден: {path}")
        if path.is_file():
            if path.suffix.lower() not in allowed:
                raise DocumentError(
                    f"формат {path.suffix or '(без расширения)'} не поддерживается; "
                    f"допустимо: {', '.join(allowed)}"
                )
            resolved = path.resolve()
            references.append(DocumentRef(resolved, resolved.parent))
            continue
        if not path.is_dir():
            raise DocumentError(f"путь не является файлом или каталогом: {path}")

        root = path.resolve()
        if recursive:
            for dirpath, dirnames, filenames in os.walk(root):
                # Скрытые каталоги не относятся к корпусу и могут быть огромными.
                dirnames[:] = sorted(d for d in dirnames if not _is_hidden(d))
                for filename in sorted(filenames):
                    candidate = Path(dirpath) / filename
                    if candidate.suffix.lower() in allowed:
                        references.append(DocumentRef(candidate.resolve(), root))
        else:
            for candidate in sorted(root.iterdir()):
                if candidate.is_file() and candidate.suffix.lower() in allowed:
                    references.append(DocumentRef(candidate.resolve(), root))

    unique: List[DocumentRef] = []
    seen = set()
    for reference in references:
        key = os.path.normcase(str(reference.path))
        if key in seen:
            continue
        seen.add(key)
        unique.append(reference)
    unique.sort(key=lambda item: os.path.normcase(str(item.path)))
    return unique


@dataclass(frozen=True)
class DocumentRef:
    """Ссылка на найденный файл и корень, из которого он получен."""

    path: Path
    root: Path

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def extension(self) -> str:
        return self.path.suffix.lower()

    @property
    def relative_path(self) -> Path:
        try:
            return self.path.relative_to(self.root)
        except ValueError:  # явный файл вне корня
            return Path(self.path.name)

    def read_bytes(self, max_bytes: int = MAX_DOCUMENT_BYTES) -> bytes:
        try:
            size = self.path.stat().st_size
        except OSError as exc:
            raise DocumentError(f"не удалось прочитать файл {self.filename}: {exc}")
        if size > max_bytes:
            raise DocumentError(
                f"файл {self.filename} больше лимита {max_bytes} байт"
            )
        try:
            return self.path.read_bytes()
        except OSError as exc:
            raise DocumentError(f"не удалось прочитать файл {self.filename}: {exc}")

    def sha256(self, max_bytes: int = MAX_DOCUMENT_BYTES) -> str:
        return hashlib.sha256(self.read_bytes(max_bytes)).hexdigest()

    def read_text(self, max_bytes: int = MAX_DOCUMENT_BYTES) -> str:
        return text_from_bytes(self.filename, self.read_bytes(max_bytes))


@dataclass(frozen=True)
class Document:
    """Прочитанный документ с текстом, хэшем и относительным путём."""

    ref: DocumentRef
    data: bytes
    text: str
    sha256: str

    @property
    def filename(self) -> str:
        return self.ref.filename

    @property
    def relative_path(self) -> Path:
        return self.ref.relative_path

    @property
    def text_stats(self) -> dict:
        return {
            "lines": len([line for line in self.text.splitlines() if line.strip()]),
            "characters": len(self.text),
        }


def load_document(ref: DocumentRef, max_bytes: int = MAX_DOCUMENT_BYTES) -> Document:
    data = ref.read_bytes(max_bytes)
    return Document(
        ref=ref,
        data=data,
        text=text_from_bytes(ref.filename, data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def load_documents(
    paths: Sequence[str],
    recursive: bool = True,
    extensions: Optional[Iterable[str]] = None,
    max_bytes: int = MAX_DOCUMENT_BYTES,
) -> List[Document]:
    """Читает все найденные документы; ошибка одного файла не скрывается."""
    return [
        load_document(ref, max_bytes)
        for ref in discover_documents(paths, recursive, extensions)
    ]


def _rtf_like(data: bytes) -> bool:
    """Настоящий RTF: заголовок и RTF-экранирование."""
    head = data.lstrip()[:5].lower().startswith(b"{\\rtf")
    return head and bool(re.search(rb"\\'[0-9a-fA-F]{2}|\\u-?\d+", data[:20000]))


def _decode_text(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "koi8-r"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def text_from_bytes(name: str, data: bytes) -> str:
    """Извлекает текст из PDF/TXT/HTML/DOCX/RTF без сетевых вызовов."""
    extension = Path(name).suffix.lower()
    if extension in (".txt", ".md", ".csv", ".xml"):
        return _decode_text(data)
    if extension in (".html", ".htm"):
        text = _decode_text(data)
        text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
        text = re.sub(r"(?is)<!--.*?-->", " ", text)
        return html.unescape(re.sub(r"<[^>]+>", " ", text))
    if extension == ".rtf":
        # RTF: \uN? — Unicode, \'hh — cp1251, иначе ASCII.
        raw = data.decode("latin-1", "replace")
        if _rtf_like(data):
            raw = re.sub(
                r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), raw
            )
            raw = re.sub(
                r"\\'([0-9a-fA-F]{2})",
                lambda m: bytes([int(m.group(1), 16)]).decode("cp1251", "replace"),
                raw,
            )
            raw = re.sub(r"\\(?:par[d]?|line|tab)\b ?", "\n", raw)
            raw = re.sub(r"\\[a-z]+-?\d* ?", " ", raw)
            return raw.replace("{", " ").replace("}", " ")
        return _decode_text(data).replace("\\par", "\n")
    if extension == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                root = ET.fromstring(archive.read("word/document.xml"))
        except (KeyError, zipfile.BadZipFile, ET.ParseError, LookupError) as exc:
            raise DocumentError(f"не удалось прочитать DOCX {name}: {exc}")
        ns = root.tag.removesuffix("document")
        separators = {ns + "tab": "\t", ns + "br": "\n", ns + "cr": "\n"}
        parts = []
        for node in root.iter():
            if node.tag == ns + "p":
                parts.append("\n")
            elif node.tag == ns + "r":
                for child in node:
                    if child.tag == ns + "t":
                        parts.append(child.text or "")
                    elif child.tag in separators:
                        parts.append(separators[child.tag])
        return "".join(parts).removeprefix("\n")
    if extension == ".pdf":
        return _pdf_text(data)
    raise DocumentError(
        f"формат {extension or '(без расширения)'} не поддерживается; "
        f"допустимо: {', '.join(SUPPORTED_EXTENSIONS)}"
    )


def _pdf_text(data: bytes) -> str:
    """Текстовый слой PDF через pypdf, если он есть; иначе читаемые строки."""
    PdfReader = None
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:  # pragma: no cover - зависит от окружения
        try:
            from PyPDF2 import PdfReader  # type: ignore
        except ImportError:
            PdfReader = None  # type: ignore
    if PdfReader is not None:
        try:
            reader = PdfReader(io.BytesIO(data))
            pages = [page.extract_text() or "" for page in reader.pages]
            text = "\n".join(pages)
            if text.strip():
                return text
        except Exception as exc:  # повреждённый PDF не должен ронять весь обход
            raise DocumentError(f"не удалось извлечь текст PDF: {type(exc).__name__}")
    # Резервный путь без сторонних библиотек: только читаемые фрагменты.
    raw = data.decode("latin-1", "ignore")
    raw = re.sub(r"\\[0-9]+", " ", raw)
    return "\n".join(re.findall(r"[\x20-\x7eА-Яа-яЁё№«»„“”–—]{3,}", raw))


def read_text(path: str, max_bytes: int = MAX_DOCUMENT_BYTES) -> str:
    """Читает текст одного файла без построения списка документов."""
    resolved = Path(path).expanduser().resolve()
    return DocumentRef(resolved, resolved.parent).read_text(max_bytes)