# SPDX-License-Identifier: GPL-3.0-or-later
"""PDF из разобранного текста акта: только стандартная библиотека.

Кириллица требует встроенного шрифта, поэтому берётся системный TrueType
(.ttf с таблицей glyf), из него вырезается подмножество использованных глифов
и встраивается как CIDFontType2 с Identity-H и ToUnicode — текст в PDF
остаётся копируемым и извлекаемым (pdftotext, PyMuPDF).

Вход — список блоков::

    {"style": "para", "runs": [{"text": "1. Текст", "sup": False, "note": False},
                               {"image": "image1.png"}]}

Стили: ``meta`` (шапка), ``title`` и ``center`` (по центру, title жирный),
``heading`` (жирный, слева), ``left`` (слева), ``para`` (по ширине, отступ
первой строки), ``gap`` (пустая строка).
"""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from pathlib import Path


class PdfError(Exception):
    """Ожидаемая ошибка сборки PDF: нет шрифта, неверный формат картинки."""


# Пары «обычный, жирный» по платформам; первый найденный обычный выигрывает.
FONT_CANDIDATES = (
    (
        "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
        "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
    ),
    ("/Library/Fonts/Times New Roman.ttf", "/Library/Fonts/Times New Roman Bold.ttf"),
    (
        "/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSerif-Bold.ttf",
    ),
    (
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    ),
    (
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    ),
    (
        "/usr/share/fonts/dejavu/DejaVuSerif.ttf",
        "/usr/share/fonts/dejavu/DejaVuSerif-Bold.ttf",
    ),
    ("C:/Windows/Fonts/times.ttf", "C:/Windows/Fonts/timesbd.ttf"),
    (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    ),
)

PAGE_W, PAGE_H = 595.28, 841.89  # A4, пункты
MARGIN_L, MARGIN_R, MARGIN_T, MARGIN_B = 62.0, 50.0, 56.0, 64.0
BODY_SIZE = 11.0
META_SIZE = 9.0
FOOTER_SIZE = 7.5
LEADING = 1.28
SUP_SCALE, SUP_RISE = 0.62, 0.38
NOTE_GRAY = 0.33
FIRST_INDENT = 22.0


def find_fonts(regular=None, bold=None):
    """Пути к шрифтам: явные или первые найденные в системе."""
    if regular:
        path = Path(regular)
        if not path.is_file():
            raise PdfError("Файл шрифта не найден")
        return path, (Path(bold) if bold and Path(bold).is_file() else None)
    for reg, bld in FONT_CANDIDATES:
        if Path(reg).is_file():
            return Path(reg), (Path(bld) if Path(bld).is_file() else None)
    raise PdfError(
        "Не найден TrueType-шрифт с кириллицей; укажите --font путь/к/шрифту.ttf"
    )


# --- TrueType ----------------------------------------------------------------


def _checksum(data):
    data += b"\0" * (-len(data) % 4)
    return sum(struct.unpack(f">{len(data) // 4}I", data)) & 0xFFFFFFFF


def build_sfnt(tables):
    tags = sorted(tables)
    count = len(tags)
    selector = count.bit_length() - 1
    search_range = 16 * (1 << selector)
    header = struct.pack(
        ">IHHHH", 0x00010000, count, search_range, selector, count * 16 - search_range
    )
    offset = 12 + 16 * count
    directory, body = b"", b""
    for tag in tags:
        data = tables[tag]
        directory += struct.pack(
            ">4sIII",
            tag.encode("latin-1"),
            _checksum(data),
            offset + len(body),
            len(data),
        )
        body += data + b"\0" * (-len(data) % 4)
    return header + directory + body


class TrueTypeFont:
    """Метрики, cmap и подмножество глифов шрифта TrueType."""

    def __init__(self, path):
        data = Path(path).read_bytes()
        if data[:4] not in (b"\x00\x01\x00\x00", b"true"):
            raise PdfError(
                "Нужен TrueType-шрифт (.ttf с glyf), а не OpenType/CFF или коллекция"
            )
        self.data = data
        count = struct.unpack(">H", data[4:6])[0]
        self.tables = {}
        for index in range(count):
            tag, _, offset, length = struct.unpack(
                ">4sIII", data[12 + 16 * index : 28 + 16 * index]
            )
            self.tables[tag.decode("latin-1")] = (offset, length)
        for need in ("head", "hhea", "hmtx", "maxp", "cmap", "loca", "glyf"):
            if need not in self.tables:
                raise PdfError(f"В шрифте нет таблицы {need}")
        head = self.table("head")
        self.units = struct.unpack(">H", head[18:20])[0]
        self.bbox = struct.unpack(">4h", head[36:44])
        self.loc_format = struct.unpack(">h", head[50:52])[0]
        hhea = self.table("hhea")
        self.ascent, self.descent = struct.unpack(">hh", hhea[4:8])
        metrics = struct.unpack(">H", hhea[34:36])[0]
        self.num_glyphs = struct.unpack(">H", self.table("maxp")[4:6])[0]
        hmtx = self.table("hmtx")
        advances = [
            struct.unpack(">H", hmtx[4 * i : 4 * i + 2])[0] for i in range(metrics)
        ]
        self.advances = advances + [advances[-1]] * (self.num_glyphs - metrics)
        self.cap_height = self.ascent
        if "OS/2" in self.tables:
            os2 = self.table("OS/2")
            fs_type = struct.unpack(">H", os2[8:10])[0]
            if fs_type & 0x000F == 0x0002:
                raise PdfError("Лицензия шрифта запрещает встраивание; укажите --font")
            if struct.unpack(">H", os2[0:2])[0] >= 2 and len(os2) >= 90:
                self.cap_height = struct.unpack(">h", os2[88:90])[0]
        self.cmap = self._read_cmap()
        self.used = {0: None}  # gid → первый символ Unicode (для ToUnicode)
        self.missing = set()
        self.name = re.sub(r"[^A-Za-z0-9-]", "", Path(path).stem) or "Font"

    def table(self, tag):
        offset, length = self.tables[tag]
        return self.data[offset : offset + length]

    def _read_cmap(self):
        cmap = self.table("cmap")
        count = struct.unpack(">H", cmap[2:4])[0]
        records = {}
        for index in range(count):
            platform, encoding, offset = struct.unpack(
                ">HHI", cmap[4 + 8 * index : 12 + 8 * index]
            )
            records[(platform, encoding)] = offset
        for key in ((3, 10), (0, 6), (0, 4), (3, 1), (0, 3), (0, 1), (0, 0)):
            if key not in records:
                continue
            offset = records[key]
            fmt = struct.unpack(">H", cmap[offset : offset + 2])[0]
            if fmt == 12:
                return self._cmap12(cmap, offset)
            if fmt == 4:
                return self._cmap4(cmap, offset)
        raise PdfError("В шрифте нет Unicode-таблицы cmap")

    @staticmethod
    def _cmap4(cmap, offset):
        seg2 = struct.unpack(">H", cmap[offset + 6 : offset + 8])[0]
        seg = seg2 // 2
        ends = struct.unpack(f">{seg}H", cmap[offset + 14 : offset + 14 + seg2])
        starts_at = offset + 16 + seg2
        starts = struct.unpack(f">{seg}H", cmap[starts_at : starts_at + seg2])
        deltas = struct.unpack(
            f">{seg}h", cmap[starts_at + seg2 : starts_at + 2 * seg2]
        )
        ranges_at = starts_at + 2 * seg2
        ranges = struct.unpack(f">{seg}H", cmap[ranges_at : ranges_at + seg2])
        mapping = {}
        for i in range(seg):
            for code in range(starts[i], ends[i] + 1):
                if code == 0xFFFF:
                    continue
                if ranges[i] == 0:
                    glyph = (code + deltas[i]) & 0xFFFF
                else:
                    at = ranges_at + 2 * i + ranges[i] + 2 * (code - starts[i])
                    glyph = struct.unpack(">H", cmap[at : at + 2])[0]
                    if glyph:
                        glyph = (glyph + deltas[i]) & 0xFFFF
                if glyph:
                    mapping[code] = glyph
        return mapping

    @staticmethod
    def _cmap12(cmap, offset):
        groups = struct.unpack(">I", cmap[offset + 12 : offset + 16])[0]
        mapping = {}
        for i in range(groups):
            start, end, glyph = struct.unpack(
                ">III", cmap[offset + 16 + 12 * i : offset + 28 + 12 * i]
            )
            for code in range(start, min(end, 0x2FFFF) + 1):
                mapping[code] = glyph + code - start
        return mapping

    def glyph(self, char):
        gid = self.cmap.get(ord(char), 0)
        if gid == 0 and not char.isspace():
            self.missing.add(char)
        return gid

    def width(self, text, size):
        return sum(self.advances[self.glyph(ch)] for ch in text) * size / self.units

    def encode(self, text):
        out = []
        for char in text:
            gid = self.glyph(char)
            if self.used.get(gid) is None:
                self.used[gid] = char
            out.append(f"{gid:04X}")
        return "<" + "".join(out) + ">"

    def _offsets(self):
        loca = self.table("loca")
        count = self.num_glyphs + 1
        if self.loc_format == 0:
            return [2 * x for x in struct.unpack(f">{count}H", loca[: 2 * count])]
        return list(struct.unpack(f">{count}I", loca[: 4 * count]))

    def subset(self):
        """Шрифт, где пусты все глифы, кроме использованных (и их компонентов).

        Номера глифов не меняются, поэтому в PDF достаточно CIDToGIDMap Identity.
        """
        glyf, offsets = self.table("glyf"), self._offsets()
        keep, stack = set(), list(self.used)
        while stack:
            gid = stack.pop()
            if gid in keep or gid >= self.num_glyphs:
                continue
            keep.add(gid)
            chunk = glyf[offsets[gid] : offsets[gid + 1]]
            if len(chunk) < 10 or struct.unpack(">h", chunk[:2])[0] >= 0:
                continue
            at = 10  # составной глиф: дописываем компоненты
            while True:
                flags, component = struct.unpack(">HH", chunk[at : at + 4])
                stack.append(component)
                at += 4 + (4 if flags & 0x0001 else 2)
                if flags & 0x0008:
                    at += 2
                elif flags & 0x0040:
                    at += 4
                elif flags & 0x0080:
                    at += 8
                if not flags & 0x0020:
                    break
        new_glyf, new_loca = bytearray(), []
        for gid in range(self.num_glyphs):
            new_loca.append(len(new_glyf))
            if gid in keep:
                new_glyf += glyf[offsets[gid] : offsets[gid + 1]]
                new_glyf += b"\0" * (-len(new_glyf) % 4)
        new_loca.append(len(new_glyf))
        head = bytearray(self.table("head"))
        head[8:12] = b"\0\0\0\0"
        head[50:52] = struct.pack(">h", 1)
        tables = {
            "head": bytes(head),
            "hhea": self.table("hhea"),
            "hmtx": self.table("hmtx"),
            "maxp": self.table("maxp"),
            "loca": struct.pack(f">{len(new_loca)}I", *new_loca),
            "glyf": bytes(new_glyf),
        }
        for tag in ("cmap", "cvt ", "fpgm", "prep"):
            if tag in self.tables:
                tables[tag] = self.table(tag)
        return build_sfnt(tables)

    def scaled(self, value):
        return round(value * 1000 / self.units)


# --- Картинки ----------------------------------------------------------------


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter(raw, width, height, bpp):
    stride = width * bpp
    out = bytearray()
    previous = bytearray(stride)
    at = 0
    for _ in range(height):
        kind = raw[at]
        line = bytearray(raw[at + 1 : at + 1 + stride])
        at += 1 + stride
        for i in range(stride):
            left = line[i - bpp] if i >= bpp else 0
            up = previous[i]
            corner = previous[i - bpp] if i >= bpp else 0
            if kind == 1:
                line[i] = (line[i] + left) & 0xFF
            elif kind == 2:
                line[i] = (line[i] + up) & 0xFF
            elif kind == 3:
                line[i] = (line[i] + (left + up) // 2) & 0xFF
            elif kind == 4:
                line[i] = (line[i] + _paeth(left, up, corner)) & 0xFF
        out += line
        previous = line
    return bytes(out)


def parse_image(data):
    """PNG или JPEG → словарь для XObject; иначе PdfError."""
    if data[:3] == b"\xff\xd8\xff":
        at = 2
        while at < len(data) - 9:
            if data[at] != 0xFF:
                at += 1
                continue
            marker = data[at + 1]
            length = struct.unpack(">H", data[at + 2 : at + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2):
                height, width = struct.unpack(">HH", data[at + 5 : at + 9])
                comps = data[at + 9]
                space = {1: "/DeviceGray", 3: "/DeviceRGB", 4: "/DeviceCMYK"}.get(comps)
                if not space:
                    break
                return {
                    "width": width,
                    "height": height,
                    "space": space,
                    "bpc": 8,
                    "filter": "/DCTDecode",
                    "data": data,
                    "parms": None,
                    "smask": None,
                }
            at += 2 + length
        raise PdfError("Неподдерживаемый JPEG")
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise PdfError("Картинка не PNG и не JPEG")
    at, idat, palette, ihdr = 8, b"", None, None
    while at < len(data):
        length = struct.unpack(">I", data[at : at + 4])[0]
        kind = data[at + 4 : at + 8]
        chunk = data[at + 8 : at + 8 + length]
        if kind == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", chunk)
        elif kind == b"PLTE":
            palette = chunk
        elif kind == b"IDAT":
            idat += chunk
        at += 12 + length
    if ihdr is None:
        raise PdfError("PNG без IHDR")
    width, height, depth, color, _, _, interlace = ihdr
    if interlace:
        raise PdfError("Чересстрочный PNG не поддерживается")
    if color in (0, 2, 3):
        colors = {0: 1, 2: 3, 3: 1}[color]
        if color == 3:
            if not palette:
                raise PdfError("PNG с палитрой без PLTE")
            space = f"[/Indexed /DeviceRGB {len(palette) // 3 - 1} <{palette.hex()}>]"
        else:
            space = "/DeviceGray" if color == 0 else "/DeviceRGB"
        parms = (
            f"<< /Predictor 15 /Colors {colors} /BitsPerComponent {depth}"
            f" /Columns {width} >>"
        )
        return {
            "width": width,
            "height": height,
            "space": space,
            "bpc": depth,
            "filter": "/FlateDecode",
            "data": idat,
            "parms": parms,
            "smask": None,
        }
    if color in (4, 6) and depth == 8:
        channels = 2 if color == 4 else 4
        pixels = _unfilter(zlib.decompress(idat), width, height, channels)
        step = channels
        color_bytes = bytearray()
        alpha = bytearray()
        for i in range(0, len(pixels), step):
            color_bytes += pixels[i : i + step - 1]
            alpha.append(pixels[i + step - 1])
        smask = {
            "width": width,
            "height": height,
            "space": "/DeviceGray",
            "bpc": 8,
            "filter": "/FlateDecode",
            "data": zlib.compress(bytes(alpha)),
            "parms": None,
            "smask": None,
        }
        return {
            "width": width,
            "height": height,
            "space": "/DeviceGray" if color == 4 else "/DeviceRGB",
            "bpc": 8,
            "filter": "/FlateDecode",
            "data": zlib.compress(bytes(color_bytes)),
            "parms": None,
            "smask": smask,
        }
    raise PdfError("Неподдерживаемый формат PNG")


# --- Объекты PDF -------------------------------------------------------------


def _utf16_hex(text):
    return "<FEFF" + text.encode("utf-16-be").hex().upper() + ">"


class _Writer:
    def __init__(self):
        self.objects = [None]

    def reserve(self):
        self.objects.append(None)
        return len(self.objects) - 1

    def put(self, number, body):
        self.objects[number] = (
            body if isinstance(body, bytes) else body.encode("latin-1")
        )

    def add(self, body):
        number = self.reserve()
        self.put(number, body)
        return number

    def stream(self, dictionary, data, compress=True):
        if compress:
            data = zlib.compress(data, 9)
            dictionary += " /Filter /FlateDecode"
        head = f"<< {dictionary} /Length {len(data)} >>\nstream\n".encode("latin-1")
        return self.add(head + data + b"\nendstream")

    def output(self, root, info):
        out = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0]
        for number in range(1, len(self.objects)):
            offsets.append(len(out))
            out += (
                f"{number} 0 obj\n".encode("latin-1")
                + self.objects[number]
                + b"\nendobj\n"
            )
        xref = len(out)
        out += f"xref\n0 {len(self.objects)}\n0000000000 65535 f \n".encode("latin-1")
        for offset in offsets[1:]:
            out += f"{offset:010d} 00000 n \n".encode("latin-1")
        out += (
            f"trailer\n<< /Size {len(self.objects)} /Root {root} 0 R"
            f" /Info {info} 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n"
        ).encode("latin-1")
        return bytes(out)


def _font_objects(writer, font, tag):
    base = f"{tag}+{font.name}"
    program = font.subset()
    file_id = writer.stream(f"/Length1 {len(program)}", program)
    x0, y0, x1, y1 = (font.scaled(v) for v in font.bbox)
    descriptor = writer.add(
        f"<< /Type /FontDescriptor /FontName /{base} /Flags 32"
        f" /FontBBox [{x0} {y0} {x1} {y1}] /ItalicAngle 0"
        f" /Ascent {font.scaled(font.ascent)} /Descent {font.scaled(font.descent)}"
        f" /CapHeight {font.scaled(font.cap_height)} /StemV 80"
        f" /FontFile2 {file_id} 0 R >>"
    )
    widths = " ".join(
        f"{gid} [{font.scaled(font.advances[gid])}]" for gid in sorted(font.used)
    )
    cid = writer.add(
        f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{base}"
        " /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >>"
        f" /FontDescriptor {descriptor} 0 R /DW 1000 /W [{widths}]"
        " /CIDToGIDMap /Identity >>"
    )
    pairs = [(gid, ch) for gid, ch in sorted(font.used.items()) if ch is not None]
    lines = []
    for start in range(0, len(pairs), 100):
        batch = pairs[start : start + 100]
        lines.append(f"{len(batch)} beginbfchar")
        lines += [
            f"<{gid:04X}> <{ch.encode('utf-16-be').hex().upper()}>" for gid, ch in batch
        ]
        lines.append("endbfchar")
    cmap = (
        "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
        "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        + "\n".join(lines)
        + "\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
    )
    to_unicode = writer.stream("", cmap.encode("latin-1"))
    return writer.add(
        f"<< /Type /Font /Subtype /Type0 /BaseFont /{base} /Encoding /Identity-H"
        f" /DescendantFonts [{cid} 0 R] /ToUnicode {to_unicode} 0 R >>"
    )


def _image_object(writer, image):
    smask = (
        f" /SMask {_image_object(writer, image['smask'])} 0 R" if image["smask"] else ""
    )
    parms = f" /DecodeParms {image['parms']}" if image["parms"] else ""
    head = (
        f"/Type /XObject /Subtype /Image"
        f" /Width {image['width']} /Height {image['height']}"
        f" /ColorSpace {image['space']} /BitsPerComponent {image['bpc']}"
        f" /Filter {image['filter']}{parms}{smask}"
    )
    data = image["data"]
    return writer.add(
        f"<< {head} /Length {len(data)} >>\nstream\n".encode("latin-1")
        + data
        + b"\nendstream"
    )


# --- Вёрстка -----------------------------------------------------------------


class _Piece:
    __slots__ = (
        "font",
        "gray",
        "height",
        "hidden",
        "image",
        "rise",
        "size",
        "text",
        "width",
    )

    def __init__(
        self,
        text,
        font,
        size,
        rise=0.0,
        gray=0.0,
        image=None,
        width=0.0,
        height=0.0,
        hidden=False,
    ):
        self.text, self.font, self.size, self.rise, self.gray = (
            text,
            font,
            size,
            rise,
            gray,
        )
        self.image, self.width, self.height, self.hidden = image, width, height, hidden


STYLES = {
    # стиль: (жирный, размер, выравнивание, отступ первой строки, интервал до)
    "meta": (False, META_SIZE, "left", 0.0, 0.0),
    "title": (True, BODY_SIZE + 1, "center", 0.0, 4.0),
    "center": (False, BODY_SIZE, "center", 0.0, 2.0),
    "heading": (True, BODY_SIZE, "left", 0.0, 6.0),
    "left": (False, BODY_SIZE, "left", 0.0, 0.0),
    "para": (False, BODY_SIZE, "justify", FIRST_INDENT, 0.0),
}


class _Layout:
    def __init__(self, fonts, images):
        self.fonts = fonts  # {"F1": TrueTypeFont, "F2": ...}
        self.images = images  # ключ → (имя ресурса, словарь картинки) или None
        self.pages = []
        self.missing_images = set()
        self._new_page()

    def _new_page(self):
        self.ops = []
        self.pages.append(self.ops)
        self.y = PAGE_H - MARGIN_T

    def _space_width(self, size):
        return self.fonts["F1"].width(" ", size)

    def _pieces(self, runs, bold, size):
        """Слова (списки кусков) и пробелы между ними."""
        words, current = [], []
        regular = "F2" if bold and "F2" in self.fonts else "F1"
        for run in runs:
            if "image" in run:
                current.append(self._image_piece(run["image"], size))
                continue
            text = run.get("text", "")
            sup = run.get("sup", False)
            gray = NOTE_GRAY if run.get("note") else 0.0
            piece_size = size * SUP_SCALE if sup else size
            rise = size * SUP_RISE if sup else 0.0
            for part in re.split(r"(\s+)", text):
                if not part:
                    continue
                if part.isspace():
                    if current:
                        words.append(current)
                        current = []
                    continue
                font = self.fonts[regular]
                if (
                    sup
                    and part[:1].isdigit()
                    and current
                    and not current[-1].image
                    and current[-1].text[-1:].isdigit()
                ):
                    # Невидимая точка: при копировании 1231¹ читается как «1231.1».
                    current.append(
                        _Piece(".", regular, piece_size, rise, gray, hidden=True)
                    )
                current.append(
                    _Piece(
                        part,
                        regular,
                        piece_size,
                        rise,
                        gray,
                        width=font.width(part, piece_size),
                    )
                )
        if current:
            words.append(current)
        return words

    def _image_piece(self, key, size):
        found = self.images.get(key)
        if not found:
            self.missing_images.add(key)
            text = "[рисунок]"
            return _Piece(text, "F1", size, width=self.fonts["F1"].width(text, size))
        name, image = found
        height = size * 1.25
        width = height * image["width"] / max(1, image["height"])
        return _Piece("", "F1", size, image=name, width=width, height=height)

    @staticmethod
    def _word_width(word):
        return sum(piece.width for piece in word)

    def _split_long(self, word, limit):
        """Слово шире строки режется посимвольно."""
        parts, current, width = [], [], 0.0
        for piece in word:
            if piece.image or self._word_width([piece]) <= limit:
                if width + piece.width > limit and current:
                    parts.append(current)
                    current, width = [], 0.0
                current.append(piece)
                width += piece.width
                continue
            for char in piece.text:
                char_width = self.fonts[piece.font].width(char, piece.size)
                if width + char_width > limit and current:
                    parts.append(current)
                    current, width = [], 0.0
                current.append(
                    _Piece(
                        char,
                        piece.font,
                        piece.size,
                        piece.rise,
                        piece.gray,
                        width=char_width,
                    )
                )
                width += char_width
        if current:
            parts.append(current)
        return parts

    def block(self, style, runs):
        if style == "gap":
            self.y -= BODY_SIZE * 0.6
            return
        bold, size, align, indent, before = STYLES.get(style, STYLES["para"])
        words = self._pieces(runs, bold, size)
        if not words:
            return
        full = PAGE_W - MARGIN_L - MARGIN_R
        space = self._space_width(size)
        lines, line, width = [], [], 0.0
        for word in words:
            limit = full - (indent if not lines else 0.0)
            word_width = self._word_width(word)
            if word_width > limit:
                for chunk in self._split_long(word, limit):
                    if line:
                        lines.append(line)
                        line, width = [], 0.0
                    lines.append([chunk])
                continue
            needed = word_width + (space if line else 0.0)
            if line and width + needed > limit:
                lines.append(line)
                line, width = [], 0.0
                needed = word_width
            line.append(word)
            width += needed
        if line:
            lines.append(line)
        self.y -= before
        if style in ("heading", "title") and self.y - 3 * size * LEADING < MARGIN_B:
            self._new_page()
        for number, words_in_line in enumerate(lines):
            tallest = max(
                [size] + [p.height for w in words_in_line for p in w if p.image]
            )
            step = max(size * LEADING, tallest * 1.1)
            if self.y - step < MARGIN_B:
                self._new_page()
            self.y -= step
            limit = full - (indent if number == 0 else 0.0)
            natural = sum(self._word_width(w) for w in words_in_line) + space * (
                len(words_in_line) - 1
            )
            x = MARGIN_L + (indent if number == 0 else 0.0)
            gap = space
            if align == "center":
                x = MARGIN_L + (full - natural) / 2
            elif (
                align == "justify"
                and number < len(lines) - 1
                and len(words_in_line) > 1
            ):
                extra = (limit - natural) / (len(words_in_line) - 1)
                if extra < size * 1.5:
                    gap = space + extra
            for index, word in enumerate(words_in_line):
                last = index == len(words_in_line) - 1
                for number_in_word, piece in enumerate(word):
                    # Пробел после слова пишется глифом: иначе при копировании
                    # из PDF слова склеиваются («№289»). Сдвиг задаёт Tm.
                    trailing = not last and number_in_word == len(word) - 1
                    self._draw(piece, x, self.y, " " if trailing else "")
                    x += piece.width
                x += gap

    def _draw(self, piece, x, y, tail=""):
        if piece.image:
            self.ops.append(
                f"q {piece.width:.2f} 0 0 {piece.height:.2f} {x:.2f} "
                f"{y - piece.height * 0.2:.2f} cm /{piece.image} Do Q"
            )
            return
        code = self.fonts[piece.font].encode(piece.text + tail)
        text = (
            f"BT {piece.gray:.2f} g /{piece.font} {piece.size:.2f} Tf "
            f"1 0 0 1 {x:.2f} {y + piece.rise:.2f} Tm {code} Tj ET"
        )
        if piece.hidden:
            # Режим 3 Tr (невидимый текст) входит в графическое состояние и
            # пережил бы ET; q…Q не даёт ему скрыть весь последующий текст.
            text = f"q 3 Tr {text} Q"
        self.ops.append(text)

    def footer(self, left_text):
        total = len(self.pages)
        font = self.fonts["F1"]
        for number, ops in enumerate(self.pages, 1):
            right = f"Страница {number} из {total}"
            width = font.width(right, FOOTER_SIZE)
            ops.append(
                f"BT 0.40 g /F1 {FOOTER_SIZE} Tf 1 0 0 1 {MARGIN_L:.2f} 34 Tm "
                f"{font.encode(left_text)} Tj ET"
            )
            ops.append(
                f"BT 0.40 g /F1 {FOOTER_SIZE} Tf 1 0 0 1 "
                f"{PAGE_W - MARGIN_R - width:.2f} 34 Tm {font.encode(right)} Tj ET"
            )


def render_pdf(blocks, path, *, title, footer, images=None, font=None, font_bold=None):
    """Пишет PDF; возвращает страницы, шрифты, пропущенные символы и картинки."""
    regular, bold = find_fonts(font, font_bold)
    fonts = {"F1": TrueTypeFont(regular)}
    if bold:
        fonts["F2"] = TrueTypeFont(bold)
    writer = _Writer()
    resources_images, bad_images = {}, []
    for number, (key, data) in enumerate(sorted((images or {}).items()), 1):
        try:
            resources_images[key] = (f"Im{number}", parse_image(data))
        except PdfError as error:
            bad_images.append({"image": key, "error": str(error)})
    layout = _Layout(fonts, resources_images)
    for block in blocks:
        layout.block(block.get("style", "para"), block.get("runs", []))
    footer_text = footer if len(footer) <= 120 else footer[:117] + "..."
    layout.footer(footer_text)

    pages_id = writer.reserve()
    # Метка подмножества (ABCDEF+Имя) детерминирована набором глифов.
    used = ",".join(str(gid) for f in fonts.values() for gid in sorted(f.used))
    digest = hashlib.sha256(used.encode()).hexdigest().upper()
    letters = "".join(chr(65 + int(c, 16) % 26) for c in digest)
    font_refs = " ".join(
        f"/{key} {_font_objects(writer, value, letters[6 * i : 6 * i + 6])} 0 R"
        for i, (key, value) in enumerate(fonts.items())
    )
    image_refs = " ".join(
        f"/{name} {_image_object(writer, image)} 0 R"
        for name, image in resources_images.values()
    )
    resources = writer.add(f"<< /Font << {font_refs} >> /XObject << {image_refs} >> >>")
    kids = []
    for ops in layout.pages:
        content = writer.stream("", "\n".join(ops).encode("latin-1"))
        kids.append(
            writer.add(
                f"<< /Type /Page /Parent {pages_id} 0 R"
                f" /MediaBox [0 0 {PAGE_W} {PAGE_H}]"
                f" /Resources {resources} 0 R /Contents {content} 0 R >>"
            )
        )
    writer.put(
        pages_id,
        f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}]"
        f" /Count {len(kids)} >>",
    )
    root = writer.add(f"<< /Type /Catalog /Pages {pages_id} 0 R >>")
    info = writer.add(
        f"<< /Title {_utf16_hex(title)} /Producer (legal-agent-harness ips_pdf) >>"
    )
    Path(path).write_bytes(writer.output(root, info))
    return {
        "pages": len(layout.pages),
        "font": regular.name,
        "font_bold": bold.name if bold else None,
        "missing_glyphs": sorted(set().union(*(f.missing for f in fonts.values()))),
        "missing_images": sorted(layout.missing_images),
        "bad_images": bad_images,
    }
