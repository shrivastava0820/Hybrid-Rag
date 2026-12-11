"""Reciprocal Rank Fusion against hand-computed scores."""

import copy

import pytest

from fusion import reciprocal_rank_fusion


def _c(chunk_id, **extra):
    return {"chunk_id": chunk_id, "source": "s.pdf", "page_number": 1, "text": chunk_id, **extra}


def test_rrf_hand_computed_example_k60():
    dense = [_c("a", score=0.9), _c("b", score=0.8), _c("c", score=0.7)]
    sparse = [_c("c", score=12.0), _c("a", score=9.0), _c("d", score=3.0)]

    fused = reciprocal_rank_fusion([dense, sparse], k=60)

    # Hand-computed, score = sum 1/(60 + rank):
    #   a: 1/61 + 1/62 = 0.016393443 + 0.016129032 = 0.032522475
    #   c: 1/63 + 1/61 = 0.015873016 + 0.016393443 = 0.032266458
    #   b: 1/62                                    = 0.016129032
    #   d: 1/63                                    = 0.015873016
    assert [c["chunk_id"] for c in fused] == ["a", "c", "b", "d"]
    assert [c["fused_score"] for c in fused] == pytest.approx(
        [0.032522475, 0.032266458, 0.016129032, 0.015873016], abs=1e-9
    )


def test_rrf_small_k_lets_consensus_beat_a_single_top_rank():
    # k=0: x = 1/1 = 1.0 ; y = 1/2 + 1/1 = 1.5 -> y wins despite x being #1 in list one.
    fused = reciprocal_rank_fusion([[_c("x"), _c("y")], [_c("y")]], k=0)
    assert [(c["chunk_id"], c["fused_score"]) for c in fused] == [("y", 1.5), ("x", 1.0)]


def test_rrf_drops_per_list_score_and_keeps_first_seen_metadata():
    dense = [_c("a", score=0.9, rerank_hint="dense")]
    sparse = [_c("a", score=42.0, rerank_hint="sparse", owner_id="alice")]

    (fused,) = reciprocal_rank_fusion([dense, sparse], k=60)

    assert "score" not in fused
    assert fused["rerank_hint"] == "dense"  # metadata from the first list that had it
    assert "owner_id" not in fused
    assert fused["fused_score"] == pytest.approx(2 / 61)


def test_rrf_does_not_mutate_inputs():
    dense = [_c("a", score=0.9), _c("b", score=0.5)]
    sparse = [_c("b", score=3.0)]
    before = copy.deepcopy([dense, sparse])
    reciprocal_rank_fusion([dense, sparse], k=60)
    assert [dense, sparse] == before


def test_rrf_handles_empty_inputs():
    assert reciprocal_rank_fusion([], k=60) == []
    assert reciprocal_rank_fusion([[], []], k=60) == []
    assert [c["chunk_id"] for c in reciprocal_rank_fusion([[], [_c("z")]], k=60)] == ["z"]
