"""Eval scoring, question validation and threshold gating (pure functions; no models)."""

import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))

import pytest  # noqa: E402

from run_eval import (  # noqa: E402
    auroc,
    check_thresholds,
    mean_metrics,
    question_metrics,
    thresholds_from,
    validate_eval_set,
    validate_question,
)


def test_single_relevant_chunk_at_rank_3():
    m = question_metrics(["a"], ["x", "y", "a", "z"])
    assert m["recall@1"] == 0
    assert m["recall@5"] == m["recall@10"] == 1
    assert m["mrr"] == pytest.approx(1 / 3)
    assert m["ndcg@10"] == pytest.approx(1 / math.log2(4))  # ideal DCG is 1 (rank 1)


def test_multi_chunk_recall_is_fractional_and_ndcg_uses_ideal_ordering():
    retrieved = ["x", "a", "y1", "y2", "y3", "y4", "b", "y5"]
    m = question_metrics(["a", "b"], retrieved)
    assert m["recall@1"] == 0
    assert m["recall@5"] == pytest.approx(0.5)
    assert m["recall@10"] == 1
    assert m["mrr"] == pytest.approx(1 / 2)  # first relevant hit
    dcg = 1 / math.log2(3) + 1 / math.log2(8)
    idcg = 1 / math.log2(2) + 1 / math.log2(3)
    assert m["ndcg@10"] == pytest.approx(dcg / idcg)


def test_hits_beyond_rank_10_do_not_count():
    retrieved = [f"x{i}" for i in range(10)] + ["a"]
    assert question_metrics(["a"], retrieved) == {
        "recall@1": 0, "recall@5": 0, "recall@10": 0, "mrr": 0.0, "ndcg@10": 0.0}


def test_mean_metrics_averages_each_metric():
    rows = [question_metrics(["a"], ["a"]), question_metrics(["a"], ["x"])]
    assert mean_metrics(rows)["recall@1"] == 0.5
    assert mean_metrics(rows)["mrr"] == 0.5
    assert mean_metrics([]) == {}


def test_auroc_counts_ties_as_half():
    # pairs: 3>1, 3>2, 2>1, 2=2 -> (3 + 0.5) / 4
    assert auroc([3.0, 2.0], [1.0, 2.0]) == pytest.approx(0.875)
    assert auroc([1.0], [5.0]) == 0
    assert auroc([], [1.0]) is None


CHUNKS = {
    "doc_1_0": "Git compresses objects to speed the transmission. Shared tail text.",
    "doc_1_1": "Shared tail text. The patch version is incremented for fixes.",
    "doc_2_0": "Branches are cheap.",
}


def _q(slice_="standard", spans=(("doc_1_0", "Git compresses objects"),), **extra):
    spans = [{"chunk_id": c, "span": s} for c, s in spans]
    return {"id": "q", "slice": slice_, "question": "?", "answerable": True,
            "expected_chunk_ids": list(dict.fromkeys(s["chunk_id"] for s in spans)),
            "answer_spans": spans, **extra}


def test_valid_single_and_multi_chunk_questions_pass():
    assert validate_question(_q(), CHUNKS) is None
    multi = _q("multi_chunk", (("doc_1_0", "Git compresses objects"), ("doc_2_0", "Branches are cheap.")))
    assert validate_question(multi, CHUNKS) is None


def test_span_must_be_verbatim_in_its_chunk():
    reason = validate_question(_q(spans=(("doc_1_0", "Git compresses the objects"),)), CHUNKS)
    assert reason.startswith("span not found verbatim in doc_1_0")
    assert validate_question(_q(spans=(("doc_9_0", "x"),)), CHUNKS) == "chunk doc_9_0 does not exist"


def test_span_in_two_chunks_is_ambiguous():
    # chunk overlap: the same text at the end of one chunk and the start of the next
    reason = validate_question(_q(spans=(("doc_1_0", "Shared tail text."),)), CHUNKS)
    assert reason.startswith("span also occurs in doc_1_1")


def test_slice_shape_rules():
    one = _q("multi_chunk")
    assert validate_question(one, CHUNKS) == "multi_chunk question needs spans in 2+ chunks"
    two = _q("standard", (("doc_1_0", "Git compresses objects"), ("doc_2_0", "Branches are cheap.")))
    assert validate_question(two, CHUNKS) == "single-chunk question must have exactly one gold chunk"
    mismatch = _q()
    mismatch["expected_chunk_ids"] = ["doc_2_0"]
    assert validate_question(mismatch, CHUNKS) == "expected_chunk_ids do not match the chunks of the answer spans"


def test_unanswerable_terms_must_be_absent_case_insensitively():
    base = {"id": "u", "slice": "unanswerable", "question": "?", "answerable": False,
            "expected_chunk_ids": [], "answer_spans": []}
    assert validate_question({**base, "absent_terms": ["LFS"]}, CHUNKS) is None
    assert validate_question({**base, "absent_terms": ["branches ARE"]}, CHUNKS) == \
        "absent term 'branches ARE' occurs in doc_2_0"
    assert validate_question({**base, "absent_terms": []}, CHUNKS) == \
        "unanswerable question has no absent_terms to verify"


def test_validate_eval_set_reports_duplicates_and_failures():
    good = _q()
    bad = {**_q(spans=(("doc_1_0", "nope"),)), "id": "q2"}
    failures = validate_eval_set([good, good, bad], CHUNKS)
    assert [f["id"] for f in failures] == ["q", "q2"]
    assert failures[0]["reason"] == "duplicate id"


SUMMARY = {
    "vector": {"overall": {"recall@5": 0.80, "mrr": 0.50, "ndcg@10": 0.6}},
    "hybrid+rerank": {"overall": {"recall@5": 1.00, "mrr": 0.90, "ndcg@10": 0.9}},
}


def test_threshold_check_reports_each_failure():
    thresholds = {"_comment": "ignored", "vector": {"recall@5": 0.85, "mrr": 0.50},
                  "hybrid+rerank": {"recall@5": 0.95, "mrr": 0.95}}
    assert check_thresholds(SUMMARY, thresholds) == [
        "vector: recall@5 = 0.8000 < threshold 0.8500",
        "hybrid+rerank: mrr = 0.9000 < threshold 0.9500",
    ]
    assert check_thresholds(SUMMARY, {"vector": {"recall@5": 0.8}}) == []


def test_threshold_for_missing_config_or_metric_fails_loudly():
    assert check_thresholds(SUMMARY, {"bm25": {"mrr": 0.1}}) == ["bm25: not evaluated"]
    assert check_thresholds(SUMMARY, {"vector": {"recall@3": 0.1}}) == ["vector: metric 'recall@3' not computed"]


def test_thresholds_are_measured_minus_margin_rounded_down():
    t = thresholds_from({"vector": {"overall": {"recall@5": 0.8667, "mrr": 0.7389, "ndcg@10": 0.02}}}, 0.03, "n")
    assert t == {"_comment": "n", "vector": {"recall@5": 0.83, "mrr": 0.70, "ndcg@10": 0.0}}
