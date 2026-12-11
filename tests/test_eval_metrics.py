"""Eval scoring and threshold gating (pure functions; no models)."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))

import pytest  # noqa: E402

from run_eval import check_thresholds, score  # noqa: E402


def test_recall_and_mrr_hand_computed():
    # ranks 1, 3, miss, 5, 6(outside k=5) -> hits: 3/5 ; MRR = (1 + 1/3 + 1/5) / 5
    ranks = [1, 3, None, 5, 6]
    metrics = score([{"rank": r} for r in ranks], top_k=5)
    assert metrics["recall@5"] == pytest.approx(3 / 5)
    assert metrics["mrr"] == pytest.approx((1 + 1 / 3 + 1 / 5) / 5)


def test_threshold_check_reports_each_failure():
    runs = [
        {"mode": "vector", "top_k": 5, "metrics": {"recall@5": 0.80, "mrr": 0.50}},
        {"mode": "hybrid", "top_k": 5, "metrics": {"recall@5": 1.00, "mrr": 0.90}},
    ]
    thresholds = {"vector": {"recall@5": 0.85, "mrr": 0.50}, "hybrid": {"recall@5": 0.95, "mrr": 0.95}}
    failures = check_thresholds(runs, thresholds)
    assert failures == [
        "vector: recall@5 = 0.8000 < threshold 0.8500",
        "hybrid: mrr = 0.9000 < threshold 0.9500",
    ]
    assert check_thresholds(runs, {"vector": {"recall@5": 0.8}}) == []


def test_threshold_for_uncomputed_metric_fails_loudly():
    runs = [{"mode": "hybrid", "top_k": 3, "metrics": {"recall@3": 1.0, "mrr": 1.0}}]
    assert check_thresholds(runs, {"hybrid": {"recall@5": 0.9}}) == [
        "hybrid: metric 'recall@5' not computed (top_k=3)"
    ]
