# SPDX-License-Identifier: GPL-3.0-or-later
"""Тесты сборки датасета из pravo.gov.ru и локальных документов (без сети)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))

import pravo_dataset  # noqa: E402

FIXTURES = REPO / "tests" / "fixtures" / "pravo_dataset"


@pytest.fixture(scope="module")
def built():
    cards, edges = pravo_dataset.load_scraper_output(FIXTURES)
    records = pravo_dataset.build_records(cards, edges)
    return cards, edges, records


def test_records_have_dataset_schema(built):
    _, _, records = built
    assert records, "ожидались записи"
    for record in records:
        assert set(pravo_dataset.COLUMNS) <= set(record)
        assert record["horizon_months"] == 12
        assert 0 <= record["position"] < record["siblings"]


def test_positive_labels_are_inside_horizon(built):
    _, _, records = built
    positives = [record for record in records if record["will_change"]]
    assert positives, "ожидались положительные записи"
    for record in positives:
        end = pravo_dataset.add_months(record["snapshot_date"], 12)
        assert record["snapshot_date"] < record["first_change_date"] <= end
        assert 1 <= record["time_to_change_months"] <= 12
        assert record["change_types"]
        assert record["change_magnitude"]


def test_federal_and_regional_segments(built):
    _, _, records = built
    segments = {record["segment"] for record in records}
    assert segments == {"federal", "regional"}
    federal = [record for record in records if record["segment"] == "federal"]
    regional = [record for record in records if record["segment"] == "regional"]
    assert federal and regional
    assert all(record["level"] == "федеральный" for record in federal)
    assert any(record["region"] == "Свердловская область" for record in regional)


def test_splits_follow_snapshot_dates(built):
    _, _, records = built
    splits = {}
    for record in records:
        splits.setdefault(pravo_dataset.split_of(record["snapshot_date"]), 0)
        splits[pravo_dataset.split_of(record["snapshot_date"])] += 1
    assert set(splits) <= {"train", "val", "test"}
    assert splits.get("train") and splits.get("test")


def test_amendment_before_publication_is_not_positive(built):
    _, _, records = built
    # правка от 2023-09-15 относится к акту, опубликованному 2023-11-02, — раньше снимка
    rows = [record for record in records
            if record["doc_number"] == "500-ПП"]
    assert rows and all(not record["will_change"] for record in rows)


def test_change_types_map_to_canonical_values(built):
    _, _, records = built
    allowed = {"clarify", "replace_value", "restructure", "indexation", "repeal_norm"}
    for record in records:
        for change_type in filter(None, record["change_types"].split(";")):
            assert change_type in allowed


def test_cli_writes_jsonl_and_stats(tmp_path):
    out = tmp_path / "dataset"
    code = pravo_dataset.main(["--from-scraper", str(FIXTURES), "--out", str(out)])
    assert code == 0
    lines = (out / "records.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines
    first = json.loads(lines[0])
    assert set(first) == set(pravo_dataset.COLUMNS)
    stats = json.loads((out / "stats.json").read_text(encoding="utf-8"))
    assert stats["records"] == len(lines)
    assert stats["source"] == "scraper"


def test_local_documents_build_dataset(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "postanovlenie.txt").write_text(
        "ПОСТАНОВЛЕНИЕ ПРАВИТЕЛЬСТВА СВЕРДЛОВСКОЙ ОБЛАСТИ от 10.01.2023 N 5-ПП\n"
        "Статья 1. Общие положения\n"
        "1. Настоящее постановление устанавливает порядок предоставления субсидий.\n"
        "2. Порядок предоставления субсидий утверждается правительством области.\n",
        encoding="utf-8")
    (corpus / "izmenenie.txt").write_text(
        "ПРИКАЗ от 01.06.2023 N 9\n"
        "1. Внести изменения в пункт 1 статьи 1 постановления от 10.01.2023 N 5-ПП.\n",
        encoding="utf-8")

    cards, edges = pravo_dataset.load_local_corpus(corpus)
    assert len(cards) == 2
    assert edges, "связь изменения должна находиться по тексту"
    records = pravo_dataset.build_records(cards, edges)
    positives = [record for record in records if record["will_change"]]
    assert positives, "изменяемая норма должна быть положительной"
    positive = positives[0]
    assert positive["article_no"] == "1"
    assert positive["point_no"] == "1"
    assert positive["region"] == "Свердловская область"
    assert positive["segment"] == "regional"


def test_federal_level_by_authority():
    """Постановление Правительства РФ — федеральный акт, хотя вид не «Федеральный закон»."""
    card = {
        "document_type": "Постановление",
        "authorities": ["Правительство Российской Федерации"],
        "number": "1703",
        "document_date": "2026-12-09",
        "publishDateShort": "2026-12-09",
    }
    assert pravo_dataset.level_of(card) == "федеральный"
    assert pravo_dataset.region_of(card) == "Российская Федерация"
    regional = {
        "document_type": "Закон",
        "authorities": ["Республика Башкортостан"],
        "number": "546-з",
        "document_date": "2026-12-03",
        "publishDateShort": "2026-12-03",
    }
    assert pravo_dataset.level_of(regional) == "региональный"
    assert pravo_dataset.region_of(regional) == "Республика Башкортостан"


def test_parse_coordinate_variants():
    assert pravo_dataset.parse_coordinate("пункт 2 статьи 5") == ("5", "2")
    assert pravo_dataset.parse_coordinate("статья 3") == ("3", None)
    assert pravo_dataset.parse_coordinate("статья 123.7-1") == ("123.7-1", None)
    assert pravo_dataset.parse_coordinate("подпункт 1 пункта 4 статьи 2") == ("2", "4")
    assert pravo_dataset.parse_coordinate(None) == (None, None)


def test_body_coordinates_from_amending_text():
    text = "В пункте 5 статьи 2 слова «старые» заменить. Пункт 7 изложить в новой редакции."
    values = pravo_dataset.body_coordinates(text)
    assert "5" in values and "7" in values


def test_ocr_number_artifacts_are_normalized():
    """«Л: 278-3» из скана должно читаться как «№ 278-3»."""
    text = ("Закон Республики Башкортостан от 3 февраля 2006 года Л: 278-3 "
            "«Об архивном деле». Внести изменения в статью 4.")
    references = pravo_dataset.extract_references(text)
    assert references, "ссылка должна распознаваться"
    assert references[0]["target"]["number"] == "278-3"
