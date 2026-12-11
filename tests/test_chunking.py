"""Chunking and PDF parsing, using the real tiktoken cl100k_base encoding."""

import math

import pytest

from ingestion import _ENCODING, chunk_all_pages, chunk_page, chunk_text, parse_pdf
from pdf_factory import make_pdf

# "a b c d e f g h i j" is 10 cl100k tokens: "a", " b", " c", ..., " j".
TEN_TOKEN_TEXT = "a b c d e f g h i j"


def test_precondition_ten_token_text_is_ten_tokens():
    assert len(_ENCODING.encode(TEN_TOKEN_TEXT)) == 10


def test_hand_computed_windows_with_overlap():
    # size 4, overlap 1 -> step 3: windows [0:4], [3:7], [6:10]; the third
    # reaches the end, so no trailing re-slice is emitted.
    assert chunk_text(TEN_TOKEN_TEXT, chunk_size=4, overlap=1) == ["a b c d", " d e f g", " g h i j"]


def test_hand_computed_windows_without_overlap_reconstruct_text():
    chunks = chunk_text(TEN_TOKEN_TEXT, chunk_size=3, overlap=0)
    assert chunks == ["a b c", " d e f", " g h i", " j"]
    assert "".join(chunks) == TEN_TOKEN_TEXT


def test_text_shorter_than_chunk_is_single_chunk():
    assert chunk_text("short text here", chunk_size=50, overlap=10) == ["short text here"]


def test_empty_text_yields_no_chunks():
    assert chunk_text("", chunk_size=50, overlap=10) == []


def test_chunk_count_and_sizes_on_long_text():
    text = " ".join(f"token{i}" for i in range(2000))
    n_tokens = len(_ENCODING.encode(text))
    size, overlap = 400, 50
    chunks = chunk_text(text, chunk_size=size, overlap=overlap)

    # Independent count: one window, plus enough further steps to cover the rest.
    assert len(chunks) == 1 + math.ceil((n_tokens - size) / (size - overlap))
    assert chunks[0] == _ENCODING.decode(_ENCODING.encode(text)[:size])
    assert text.endswith(chunks[-1])
    for chunk in chunks:
        assert len(_ENCODING.encode(chunk)) <= size + 1  # +1: re-encoding a slice may re-merge one boundary


def test_consecutive_chunks_share_the_overlap_text():
    text = " ".join(f"w{i}" for i in range(500))
    tokens = _ENCODING.encode(text)
    chunks = chunk_text(text, chunk_size=60, overlap=15)
    for i in range(len(chunks) - 1):
        shared = _ENCODING.decode(tokens[(i + 1) * 45 : i * 45 + 60])
        assert chunks[i].endswith(shared)
        assert chunks[i + 1].startswith(shared)


@pytest.mark.parametrize(("size", "overlap"), [(4, 4), (4, 5), (4, -1), (0, 0), (-3, 0)])
def test_invalid_size_or_overlap_is_rejected(size, overlap):
    with pytest.raises(ValueError):
        chunk_text(TEN_TOKEN_TEXT, chunk_size=size, overlap=overlap)


def test_chunk_page_carries_metadata_and_stable_ids():
    page = {"text": TEN_TOKEN_TEXT, "page_number": 7, "source": "guide.pdf"}
    chunks = chunk_page(page, chunk_size=4, overlap=1)
    assert [c["chunk_id"] for c in chunks] == ["guide.pdf_7_0", "guide.pdf_7_1", "guide.pdf_7_2"]
    assert {c["page_number"] for c in chunks} == {7}
    assert {c["source"] for c in chunks} == {"guide.pdf"}
    assert [c["text"] for c in chunks] == ["a b c d", " d e f g", " g h i j"]


def test_chunk_all_pages_flattens_in_order():
    pages = [
        {"text": "alpha beta", "page_number": 1, "source": "x.pdf"},
        {"text": "gamma delta", "page_number": 2, "source": "x.pdf"},
    ]
    assert [c["chunk_id"] for c in chunk_all_pages(pages)] == ["x.pdf_1_0", "x.pdf_2_0"]


def test_parse_pdf_extracts_pages_and_skips_blank_ones(tmp_path):
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(make_pdf(["First page text", "", "Third page text"]))

    pages = parse_pdf(pdf)

    assert [(p["page_number"], p["source"]) for p in pages] == [(1, "doc.pdf"), (3, "doc.pdf")]
    assert pages[0]["text"] == "First page text"
    assert pages[1]["text"] == "Third page text"
