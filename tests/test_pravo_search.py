"""Поисковые параметры инструмента загрузки НПА. Сеть не используется."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "pravo_scraper", ROOT / "tools" / "pravo_scraper.py"
)
scraper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scraper)

FZ = "82a8bf1c-3bc7-47ed-827f-7affd43a7f27"
UKAZ = "0790e34b-784b-4372-884e-3282622a24bd"
DOCUMENT_TYPES = [
    {"weight": 97, "name": "Федеральный закон", "id": FZ},
    {"weight": 96, "name": "Указ", "id": UKAZ},
    {
        "weight": 1,
        "name": "Федеральный конституционный закон",
        "id": "93273da3-3133-4acf-96c2-4adc1ae70e19",
    },
]


def _query(*argv):
    parser = scraper.build_parser()
    args = parser.parse_args([*argv, "--output", "out"])
    scraper.validate_args(parser, args)
    return scraper.build_query(parser, args)


def test_query_search_by_name_dates_and_types():
    query = _query(
        "--query",
        "Гражданский кодекс",
        "--document-date-from",
        "2020-01-01",
        "--document-date-to",
        "2024-12-31",
        "--document-types",
        f"{FZ}, Указ",
    )
    assert query["Name"] == "Гражданский кодекс"
    assert query["DocumentDateFrom"] == "01.01.2020"
    assert query["DocumentDateTo"] == "31.12.2024"
    assert query["DocumentTypes"] == [FZ, "Указ"]


def test_published_period_still_works():
    query = _query("--published-from", "2022-12-01", "--published-to", "2022-12-31")
    assert query["PublishDateFrom"] == "01.12.2022"
    assert query["PublishDateTo"] == "31.12.2022"
    assert "Name" not in query


def test_empty_query_is_rejected():
    parser = scraper.build_parser()
    args = parser.parse_args(["--query", "  ", "--output", "out"])
    with pytest.raises(SystemExit):
        scraper.validate_args(parser, args)


def test_numeric_document_type_is_rejected():
    # Портал отвечает 400 на числовые ID; ловим это до сети.
    parser = scraper.build_parser()
    args = parser.parse_args(
        ["--query", "закон", "--document-types", "1,2", "--output", "out"]
    )
    with pytest.raises(SystemExit):
        scraper.validate_args(parser, args)


def test_document_date_period_requires_both_ends():
    parser = scraper.build_parser()
    args = parser.parse_args(
        ["--query", "закон", "--document-date-from", "2020-01-01", "--output", "out"]
    )
    with pytest.raises(SystemExit):
        scraper.validate_args(parser, args)

class _Response:
    def __init__(self, url, data):
        self.url, self.data = url, data
        self.headers = {"Content-Length": str(len(data))}

    def read(self, size=-1):
        return self.data

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _item(number, type_id=FZ):
    return {
        "eoNumber": f"00012022120100{number:02d}",
        "complexName": f"Федеральный закон от 01.12.2022 № {number}-ФЗ",
        "name": "",
        "number": f"{number}-ФЗ",
        "documentDate": "2022-12-01T00:00:00",
        "publishDateShort": "2022-12-01T00:00:00",
        "documentTypeId": type_id,
    }


class FakePortal:
    """Портал публикаций в памяти: 25 актов, постраничная выдача."""

    def __init__(self, items=None):
        self.items = items or [_item(n) for n in range(1, 26)]
        self.urls = []

    def open(self, request, timeout):
        url = request.full_url
        self.urls.append(url)
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        if parts.path == "/robots.txt":
            body = b"User-Agent: *\nDisallow:\n"
        elif parts.path == "/api/DocumentTypes":
            body = json.dumps(DOCUMENT_TYPES).encode()
        elif parts.path == "/api/Documents":
            size, page = int(params["PageSize"][0]), int(params["Index"][0])
            chunk = self.items[(page - 1) * size : page * size]
            body = json.dumps(
                {
                    "items": chunk,
                    "itemsTotalCount": len(self.items),
                    "pagesTotalCount": -(-len(self.items) // size),
                    "currentPage": page,
                }
            ).encode()
        elif parts.path == "/api/Document":
            eo = params["eoNumber"][0]
            item = next(i for i in self.items if i["eoNumber"] == eo)
            body = json.dumps(item).encode()
        else:
            raise OSError("нет ответа")
        return _Response(url, body)


def _client(portal):
    return scraper.Client(
        base_url="http://publication.pravo.gov.ru",
        delay=scraper.MIN_DELAY,
        opener=portal,
        sleep=lambda _: None,
    )


def test_document_types_resolve_names_and_repeat_parameter():
    portal = FakePortal()
    client = _client(portal)
    ids = scraper.document_type_ids(client, [FZ.upper(), "указ", "Федеральный  закон"])
    assert ids == [FZ, UKAZ]
    list(client.listing({"PageSize": 10, "DocumentTypes": ids}, 1))
    query = parse_qs(urlsplit(portal.urls[-1]).query)
    # Через запятую API отвечает 400; несколько видов — повтором параметра.
    assert query["DocumentTypes"] == [FZ, UKAZ]


def test_unknown_document_type_is_reported_with_hint():
    with pytest.raises(scraper.ScraperError, match="похожие: федеральный закон"):
        scraper.document_type_ids(_client(FakePortal()), ["федеральный"])


def test_guid_document_types_need_no_dictionary():
    portal = FakePortal()
    assert scraper.document_type_ids(_client(portal), [FZ]) == [FZ]
    assert not any("/api/DocumentTypes" in url for url in portal.urls)


def test_listing_rejects_ignored_type_filter():
    portal = FakePortal([_item(1, UKAZ)])
    with pytest.raises(scraper.ScraperError, match="другого вида"):
        list(_client(portal).listing({"PageSize": 10, "DocumentTypes": [FZ]}, 1))


def _collect(tmp_path, portal, **kwargs):
    return scraper.collect(
        _client(portal),
        tmp_path / "out",
        download_pdf=False,
        resolve=False,
        **kwargs,
    )


def test_truncated_listing_is_partial_with_totals(tmp_path):
    manifest = _collect(tmp_path, FakePortal(), query={"PageSize": 10}, max_pages=1)
    assert manifest["status"] == "partial"
    assert manifest["listing_complete"] is False
    assert manifest["listing"] == {
        "items_total": 25,
        "pages_total": 3,
        "pages_seen": 1,
        "selected": 10,
    }


def test_full_listing_is_completed(tmp_path):
    manifest = _collect(
        tmp_path, FakePortal(), query={"PageSize": 10}, max_pages=3, limit=25
    )
    assert manifest["status"] == "completed"
    assert manifest["listing"]["pages_seen"] == 3
    assert manifest["documents_count"] == 25


def test_collect_refuses_to_drop_explicit_eo_numbers(tmp_path):
    portal = FakePortal()
    eo_numbers = [item["eoNumber"] for item in portal.items[:3]]
    with pytest.raises(scraper.ScraperError, match="увеличьте --limit"):
        _collect(tmp_path, portal, eo_numbers=eo_numbers, limit=2)


def _args(*argv):
    parser = scraper.build_parser()
    args = parser.parse_args([*argv, "--output", "out"])
    scraper.validate_args(parser, args)
    return args


def test_limit_grows_to_explicit_eo_numbers():
    eo = [f"--eo-number={n:016d}" for n in range(1, 13)]
    assert _args(*eo).limit == 12
    assert _args("--eo-number", "0" * 16).limit == scraper.DEFAULT_LIMIT


def test_explicit_limit_below_eo_numbers_is_rejected():
    with pytest.raises(SystemExit):
        _args("--eo-number", "0" * 16, "--eo-number", "1" * 16, "--limit", "1")


def test_main_returns_3_for_partial(tmp_path, monkeypatch, capsys):
    portal = FakePortal()
    real = scraper.Client

    def client(**kwargs):
        return real(**{**kwargs, "opener": portal, "sleep": lambda _: None})

    monkeypatch.setattr(scraper, "Client", client)
    code = scraper.main(
        [
            "--published-from", "2022-12-01", "--published-to", "2022-12-31",
            "--document-types", "Федеральный закон",
            "--metadata-only", "--no-resolve", "--http",
            "--output", str(tmp_path / "out"),
        ]
    )
    assert code == 3
    err = capsys.readouterr().err
    assert "обработано 10 из 25" in err
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text("utf-8"))
    assert manifest["query"]["DocumentTypes"] == [FZ]
