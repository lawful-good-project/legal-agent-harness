import json
from pathlib import Path
import sys
import pytest
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from legal_agent_harness.validation_app import build_cases, extract_graph, review_record, append_review, render_form

@pytest.mark.parametrize("article", ["Статью 1259", "Статья 1259", "ст. 1259", "ст 1259"])
def test_extracts_article_number(article):
    graph = extract_graph("act.txt", f"{article} дополнить пунктом 3.".encode("utf-8"))
    assert graph["records"][0]["norm_id"] == "document/article/1259"
    assert graph["edges"][0]["to"] == "norm:1259"
    assert graph["records"][0]["predicate"] == "дополнена"

@pytest.mark.parametrize("wording, predicate", [
    ("изложить в следующей редакции", "изложена_в_новой_редакции"),
    ("ИЗЛОЖИТЬ  В  СЛЕДУЮЩЕЙ  РЕДАКЦИИ", "изложена_в_новой_редакции"),
    ("изложить", "изложена_в_новой_редакции"),
    ("изменить", "изменена"),
])
def test_extracts_new_wording_predicate(wording, predicate):
    graph = extract_graph("act.txt", f"Статья 1259 {wording}.".encode("utf-8"))
    assert graph["records"][0]["predicate"] == predicate
    assert graph["edges"][0]["relation"] == predicate

@pytest.mark.parametrize("text, article", [
    ("пункт 1 статьи 1259 изложить в следующей редакции", "1259"),
    ("Статью 1259 изложить в следующей редакции", "1259"),
    # 143-ФЗ от 28.05.2022, ст. 1, п. 6:
    # https://rospatent.gov.ru/ru/documents/fed-zakon-143-28052022/download#page=2
    ("6) пункт 1 статьи 1537 изложить в следующей редакции:", "1537"),
    # 303-ФЗ от 31.07.2020, ст. 7, п. 12:
    # https://www.consultant.ru/document/cons_doc_LAW_358791/6a73a7e61adc45fc3dd224c0e7194a1392c8b071/
    ("12) статью 11 изложить в следующей редакции:", "11"),
    # 137-ФЗ от 27.07.2006, ст. 1, пп. 5, 58:
    # https://rulaws.ru/laws/Federalnyy-zakon-ot-27.07.2006-N-137-FZ/
    ("5) статью 6.1 изложить в следующей редакции:", "6.1"),
    ("58) статью 81 изложить в следующей редакции:", "81"),
])
def test_extracts_new_wording_from_amendment_fragments(text, article):
    graph = extract_graph("act.txt", text.encode("utf-8"))
    assert graph["records"][0]["norm_id"] == f"document/article/{article}"
    assert graph["records"][0]["predicate"] == "изложена_в_новой_редакции"
    assert graph["edges"][0]["to"] == f"norm:{article}"
    assert graph["edges"][0]["relation"] == "изложена_в_новой_редакции"


def test_genitive_article_reference_without_amendment_has_no_edge():
    text = "Действует в соответствии с пунктом 1 статьи 1259."
    graph = extract_graph("act.txt", text.encode("utf-8"))
    assert graph["edges"] == []
    assert [record["norm_id"] for record in graph["records"]] == [
        "document/article/не определена"
    ]


@pytest.mark.parametrize(
    ("text", "predicate"),
    [
        (
            "Статью 1259 после слов «текст» дополнить словами «новый текст».",
            "изменена",
        ),
        ("Статью 1259 ДОПОЛНИТЬ\u00a0СЛОВОМ «новый».", "изменена"),
        # 503-ФЗ от 05.12.2022, ст. 1, п. 9, подп. «а» и п. 11 (фрагменты):
        # https://rospatent.gov.ru/ru/documents/fed-zakon-503-05122022
        (
            'а) абзац первый пункта 1 после слов "в предоставлении исключительного '
            'права на такое географическое указание" дополнить словами',
            "изменена",
        ),
        ("11) статью 1535 дополнить пунктом 4 следующего содержания:", "дополнена"),
        ("Статью 1259 дополнить абзацем: «дополнить словами».", "дополнена"),
    ],
    ids=["words", "word-nbsp", "503-fz-text", "503-fz-new-item", "quoted-words"],
)
def test_distinguishes_word_insertions_from_structural_additions(text, predicate):
    graph = extract_graph("act.txt", text.encode("utf-8"))
    assert [record["predicate"] for record in graph["records"]] == [predicate]
    assert [edge["relation"] for edge in graph["edges"]] == [predicate]


@pytest.mark.parametrize("reference, number", [
    ("статью 12", "12"),
    ("статью 12.1", "12.1"),
    ("ст. 12", "12"),
    ("ст. 12.1", "12.1"),
    ("СТ.\u00a012.1", "12.1"),
])
def test_repeal_article_reference(reference, number):
    text = f"Признать {reference} утратившей силу."
    graph = extract_graph("act.txt", text.encode("utf-8"))
    case, = build_cases(graph)
    assert case["expected"]["norm_id"] == f"document/article/{number}"
    assert case["expected"]["predicate"] == "признана_утратившей_силу"
    assert graph["edges"][0]["relation"] == case["expected"]["predicate"]


def test_repeal_does_not_cross_sentence_boundary():
    text = "Признать статью 12.1 действующей. Утратившей силу считать другую норму."
    graph = extract_graph("act.txt", text.encode("utf-8"))
    assert not any(e["relation"] == "признана_утратившей_силу" for e in graph["edges"])


def test_extracts_directed_amendment_graph(tmp_path):
    data = "Федеральный закон. Статья 1252 дополнить с 2020-01-01".encode("utf-8")
    graph = extract_graph("act.txt", data, "Duma", "RU")
    assert graph["edges"][0]["from"].startswith("act:")
    assert graph["edges"][0]["to"] == "norm:1252"
    assert graph["records"][0]["predicate"] == "дополнена"
    assert graph["records"][0]["effective_from"] == "2020-01-01"

def test_review_is_bounded_and_append_only(tmp_path):
    graph = extract_graph("act.txt", b"Article 1 changed")
    review = review_record(graph, 10, "Checked", "session-1")
    assert review["expert_approved"] is True
    assert review["score"] == 10
    path = tmp_path / "reviews.jsonl"
    append_review(path, review)
    append_review(path, review)
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2

@pytest.mark.parametrize("comments", ["", "   ", None])
def test_review_below_10_requires_comment(comments):
    graph = extract_graph("act.txt", b"Article 1 changed")
    for score in (0, 9):
        with pytest.raises(ValueError, match="При оценке ниже 10 нужен комментарий"):
            review_record(graph, score, comments, "session-1")


def test_review_below_10_with_comment_is_accepted():
    graph = extract_graph("act.txt", b"Article 1 changed")
    review = review_record(graph, 0, "статья не найдена", "session-1")
    assert review["score"] == 0
    # expert_approved — подпись эксперта под проверкой, а не вердикт о качестве.
    assert review["expert_approved"] is True


def test_review_rejects_invalid_score():
    graph = extract_graph("act.txt", b"Article 1 changed")
    for score in (-1, 11):
        try:
            review_record(graph, score, "", "session-1")
        except ValueError:
            pass
        else:
            assert False

def test_render_form_uses_defaults():
    page = render_form()
    assert "name='authority' value='не указан'" in page
    assert "name='jurisdiction' value='RU'" in page
    assert "name='score' value='' required" in page

def test_render_form_keeps_values_escaped_and_never_token():
    values = {
        "authority": "Госдума 'ФС' <РФ>",
        "jurisdiction": "RU",
        "score": "7",
        "comments": "</textarea><script>x</script>",
        "hf_token": "hf_secret",
    }
    page = render_form(values=values)
    assert "value='Госдума &#x27;ФС&#x27; &lt;РФ&gt;'" in page
    assert "name='score' value='7'" in page
    assert "&lt;/textarea&gt;&lt;script&gt;x&lt;/script&gt;</textarea>" in page
    assert "<script>" not in page
    assert "hf_secret" not in page
