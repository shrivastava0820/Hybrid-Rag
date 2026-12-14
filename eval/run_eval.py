"""Retrieval eval: recall@1/5/10, MRR@10 and nDCG@10 for six retrieval configs.

Configs (each returns a ranked top-10):
  vector          dense (bge-small) nearest neighbours
  bm25            BM25 over the same chunks
  hybrid          RRF fusion of dense top-30 + BM25 top-30 (no reranker)
  *+rerank        the config's top-20 re-scored by the cross-encoder
                  (hybrid+rerank is exactly what /ask serves: retrieval.retrieve_hybrid)

The question set (eval/eval_set.json) has slices: standard, paraphrased,
keyword (exact terms / IDs), multi_chunk (answer spread over 2+ chunks) and
unanswerable (no chunk in the corpus answers it). Every answerable question
stores, per relevant chunk, a verbatim answer span; before anything is
scored, the spans are checked against the corpus as chunked by the ingest
pipeline (span must occur in that chunk and in no other chunk). Unanswerable
questions list terms that must not occur anywhere in the corpus. A set that
fails validation stops the run.

Run (in-process; what CI runs; no server, no LLM, no secrets):

    python eval/run_eval.py --check-thresholds       # validate, run all configs, write results
    python eval/run_eval.py --validate-only          # spans only (seconds, no models)

Against a running API (--base-url): only "vector" and "hybrid+rerank" can be
requested through /ask; the eval PDFs must be ingested for the key's owner.

Metrics (answerable questions only; rel = the question's relevant chunk ids):
  recall@k  |rel ∩ top-k| / |rel|, averaged over questions
  MRR       1 / rank of the first relevant chunk in the top 10 (0 if none)
  nDCG@10   binary-relevance DCG@10 / ideal DCG@10
Unanswerable questions are reported separately: the cross-encoder's top-1
score for them vs. answerable questions, and the AUROC of that score as an
"is this answerable?" signal (reranked configs only; other scores aren't comparable).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parent
EVAL_SET_PATH = EVAL_DIR / "eval_set.json"
DROPPED_PATH = EVAL_DIR / "dropped_questions.json"
THRESHOLDS_PATH = EVAL_DIR / "thresholds.json"
RESULTS_JSON_PATH = EVAL_DIR / "eval_results.json"
RESULTS_MD_PATH = EVAL_DIR / "RESULTS.md"
EVAL_OWNER = "eval"

BASES = ("vector", "bm25", "hybrid")
CONFIGS = ("vector", "vector+rerank", "bm25", "bm25+rerank", "hybrid", "hybrid+rerank")
HTTP_CONFIGS = {"vector": "vector", "hybrid+rerank": "hybrid"}
DEPTH = 10
K_VALUES = (1, 5, 10)
METRICS = ("recall@1", "recall@5", "recall@10", "mrr", "ndcg@10")
SLICES = ("standard", "paraphrased", "keyword", "multi_chunk")
THRESHOLD_METRICS = ("recall@5", "mrr", "ndcg@10")

sys.path.insert(0, str(REPO_ROOT / "src"))


# --- metrics (pure) --------------------------------------------------------------


def question_metrics(relevant: list[str], retrieved: list[str]) -> dict:
    """recall@1/5/10, reciprocal rank and nDCG@10 for one question."""
    rel = set(relevant)
    top = retrieved[:DEPTH]
    out = {f"recall@{k}": len(rel & set(top[:k])) / len(rel) for k in K_VALUES}
    first = next((i for i, cid in enumerate(top, 1) if cid in rel), None)
    out["mrr"] = 1.0 / first if first else 0.0
    dcg = sum(1.0 / math.log2(i + 1) for i, cid in enumerate(top, 1) if cid in rel)
    idcg = sum(1.0 / math.log2(i + 1) for i in range(1, min(len(rel), DEPTH) + 1))
    out["ndcg@10"] = dcg / idcg
    return out


def mean_metrics(rows: list[dict]) -> dict:
    return {m: sum(r[m] for r in rows) / len(rows) for m in METRICS} if rows else {}


def auroc(positive: list[float], negative: list[float]) -> float | None:
    """P(score of a random positive > score of a random negative); ties count 1/2."""
    if not positive or not negative:
        return None
    wins = sum((p > n) + 0.5 * (p == n) for p in positive for n in negative)
    return wins / (len(positive) * len(negative))


# --- question set validation ------------------------------------------------------


def load_corpus_chunks(data_dir: Path) -> dict[str, str]:
    """chunk_id -> text, chunked exactly like the ingest pipeline does."""
    import ingestion

    pages = ingestion.parse_all_pdfs(data_dir)
    return {c["chunk_id"]: c["text"] for c in ingestion.chunk_all_pages(pages)}


def validate_question(item: dict, chunks: dict[str, str]) -> str | None:
    """None if the question is valid, else the reason it fails."""
    if not item.get("answerable", True):
        if item.get("expected_chunk_ids") or item.get("answer_spans"):
            return "unanswerable question lists expected chunks/spans"
        terms = item.get("absent_terms") or []
        if not terms:
            return "unanswerable question has no absent_terms to verify"
        for term in terms:
            hits = [cid for cid, text in chunks.items() if term.lower() in text.lower()]
            if hits:
                return f"absent term {term!r} occurs in {hits[0]}"
        return None

    spans = item.get("answer_spans") or []
    if not spans:
        return "no answer spans"
    for s in spans:
        cid, span = s["chunk_id"], s["span"]
        if cid not in chunks:
            return f"chunk {cid} does not exist"
        if span not in chunks[cid]:
            return f"span not found verbatim in {cid}: {span!r}"
        others = [o for o, text in chunks.items() if o != cid and span in text]
        if others:
            return f"span also occurs in {others[0]} (gold chunk ambiguous): {span!r}"
    span_chunks = list(dict.fromkeys(s["chunk_id"] for s in spans))
    if span_chunks != item["expected_chunk_ids"]:
        return "expected_chunk_ids do not match the chunks of the answer spans"
    if item["slice"] == "multi_chunk" and len(span_chunks) < 2:
        return "multi_chunk question needs spans in 2+ chunks"
    if item["slice"] != "multi_chunk" and len(span_chunks) != 1:
        return "single-chunk question must have exactly one gold chunk"
    return None


def validate_eval_set(items: list[dict], chunks: dict[str, str]) -> list[dict]:
    ids = [q["id"] for q in items]
    dupes = {i for i in ids if ids.count(i) > 1}
    failures = [{"id": i, "reason": "duplicate id"} for i in sorted(dupes)]
    for item in items:
        reason = validate_question(item, chunks)
        if reason:
            failures.append({"id": item["id"], "slice": item.get("slice"),
                             "question": item["question"], "reason": reason})
    return failures


# --- retrieval backends -------------------------------------------------------------


class InProcessRetriever:
    """Private SQLite + in-memory Qdrant index of the PDFs; calls src/ retrieval code."""

    configs = CONFIGS

    def __init__(self, data_dir: Path) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rag-eval-")
        os.environ["DATABASE_URL"] = f"sqlite:///{Path(self._tmp.name, 'eval.db').as_posix()}"
        os.environ["DATA_DIR"] = str(data_dir)

        from qdrant_client import QdrantClient

        from config import FUSION_CANDIDATE_POOL, RERANK_TOP_N, RRF_K
        import db
        import fusion
        import index_sync
        import ingest_pipeline
        import reranker
        import retrieval
        import sparse
        import vectorstore

        self.pool, self.rerank_n, self.rrf_k = FUSION_CANDIDATE_POOL, RERANK_TOP_N, RRF_K
        self._fusion, self._reranker, self._retrieval, self._sparse = fusion, reranker, retrieval, sparse
        qdrant = QdrantClient(location=":memory:")
        vectorstore.get_client = lambda: qdrant  # one shared in-memory instance

        db.init_db()
        model = retrieval.get_model()
        pdfs = sorted(data_dir.glob("*.pdf"))
        if not pdfs:
            raise SystemExit(f"no PDFs found in {data_dir}")
        started = time.perf_counter()
        for pdf in pdfs:
            summary = ingest_pipeline.ingest_document(pdf, model=model, owner_id=EVAL_OWNER)
            print(f"ingested {summary['source']}: {summary['pages']} pages, {summary['chunks']} chunks")
        print(f"indexing took {time.perf_counter() - started:.1f}s")
        index_sync.rebuild()
        sparse.get_index()
        self.indexed_ids = set(sparse._chunk_lookup)  # every chunk id the retrievers can return

    @staticmethod
    def expected_id(chunk_id: str) -> str:
        return f"{EVAL_OWNER}:{chunk_id}"

    def retrieve_all(self, question: str) -> dict[str, list[dict]]:
        """{config: top-10 [{chunk_id, rerank_score?}]} for one question."""
        dense = self._retrieval.retrieve_vector(question, top_k=self.pool, owner_id=EVAL_OWNER)
        bm25 = self._sparse.search(question, top_k=self.pool, owner_id=EVAL_OWNER)
        fused = self._fusion.reciprocal_rank_fusion([dense, bm25], k=self.rrf_k)
        out = {}
        for name, ranked in (("vector", dense), ("bm25", bm25), ("hybrid", fused)):
            out[name] = [{"chunk_id": c["chunk_id"]} for c in ranked[:DEPTH]]
            # Same call retrieve_hybrid makes: rerank the top RERANK_TOP_N, keep the top 10.
            reranked = self._reranker.rerank(question, ranked[: self.rerank_n], top_k=DEPTH)
            out[f"{name}+rerank"] = [{"chunk_id": c["chunk_id"], "rerank_score": c["rerank_score"]}
                                     for c in reranked]
        return out


class HttpRetriever:
    configs = tuple(HTTP_CONFIGS)

    def __init__(self, base_url: str, api_key: str, owner_prefix: str | None) -> None:
        import requests

        self._requests = requests
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.owner_prefix = owner_prefix
        self.indexed_ids = None

    def expected_id(self, chunk_id: str) -> str:
        return f"{self.owner_prefix}:{chunk_id}" if self.owner_prefix else chunk_id

    def retrieve_all(self, question: str) -> dict[str, list[dict]]:
        out = {}
        for config, mode in HTTP_CONFIGS.items():
            response = self._requests.post(
                f"{self.base_url}/ask",
                json={"question": question, "mode": mode, "top_k": DEPTH},
                headers={"X-API-Key": self.api_key},
                timeout=300,
            )
            response.raise_for_status()
            out[config] = [{"chunk_id": s["chunk_id"], **({"rerank_score": s["rerank_score"]}
                            if s.get("rerank_score") is not None else {})}
                           for s in response.json()["sources"]]
        return out


# --- run + report --------------------------------------------------------------------


def run_eval(retriever, items: list[dict]) -> dict:
    per_question = []
    started = time.perf_counter()
    for n, item in enumerate(items, 1):
        relevant = [retriever.expected_id(c) for c in item["expected_chunk_ids"]]
        if retriever.indexed_ids is not None and not set(relevant) <= retriever.indexed_ids:
            raise SystemExit(f"{item['id']}: gold chunk not in the index (chunking changed?): {relevant}")
        results = retriever.retrieve_all(item["question"])
        row = {"id": item["id"], "slice": item["slice"], "answerable": item["answerable"],
               "relevant": relevant, "configs": {}}
        for config, ranked in results.items():
            ids = [c["chunk_id"] for c in ranked]
            entry = {"retrieved": ids}
            if ranked and "rerank_score" in ranked[0]:
                entry["top1_rerank_score"] = ranked[0]["rerank_score"]
            if item["answerable"]:
                entry["metrics"] = question_metrics(relevant, ids)
            row["configs"][config] = entry
        per_question.append(row)
        if n % 20 == 0:
            print(f"  {n}/{len(items)} questions ({time.perf_counter() - started:.0f}s)")
    return summarize(per_question, retriever.configs)


def summarize(per_question: list[dict], configs) -> dict:
    answerable = [q for q in per_question if q["answerable"]]
    unanswerable = [q for q in per_question if not q["answerable"]]
    summary = {}
    for config in configs:
        rows = [q["configs"][config]["metrics"] for q in answerable]
        by_slice = {s: mean_metrics([q["configs"][config]["metrics"] for q in answerable if q["slice"] == s])
                    for s in SLICES}
        entry = {"overall": mean_metrics(rows), "slices": by_slice,
                 "misses@10": [q["id"] for q in answerable if q["configs"][config]["metrics"]["recall@10"] == 0]}
        pos = [q["configs"][config]["top1_rerank_score"] for q in answerable
               if "top1_rerank_score" in q["configs"][config]]
        neg = [q["configs"][config]["top1_rerank_score"] for q in unanswerable
               if "top1_rerank_score" in q["configs"][config]]
        if pos and neg:
            entry["unanswerable"] = {
                "mean_top1_score_answerable": sum(pos) / len(pos),
                "mean_top1_score_unanswerable": sum(neg) / len(neg),
                "max_top1_score_unanswerable": max(neg),
                "answerable_below_max_unanswerable": sum(p <= max(neg) for p in pos),
                "auroc": auroc(pos, neg),
            }
        summary[config] = entry
    counts = defaultdict(int)
    for q in per_question:
        counts[q["slice"]] += 1
    return {"counts": dict(counts), "num_answerable": len(answerable),
            "num_unanswerable": len(unanswerable), "summary": summary, "questions": per_question}


def _fmt(x: float | None, pct: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"{x:.1%}" if pct else f"{x:.3f}"


def render_markdown(report: dict, meta: dict, dropped: list[dict], items: list[dict] = ()) -> str:
    s = report["summary"]
    L = ["# Retrieval eval results", "",
         "Generated by `python eval/run_eval.py`. "
         "Every number below comes from that run; nothing is edited by hand.", "",
         "## Run", "",
         f"- Date (UTC): {meta['date']}",
         f"- Corpus: {meta['num_pdfs']} PDFs in `data/`, {meta['num_chunks']} chunks "
         f"({meta['chunk_size']} tokens, {meta['chunk_overlap']} overlap)",
         f"- Embedder: `{meta['embedder']}`; reranker: `{meta['reranker']}`",
         f"- Hybrid: RRF (k={meta['rrf_k']}) over dense top-{meta['pool']} + BM25 top-{meta['pool']}; "
         f"rerank configs re-score each config's top-{meta['rerank_n']}",
         f"- Questions: {report['num_answerable']} answerable + {report['num_unanswerable']} unanswerable "
         f"({', '.join(f'{k}: {v}' for k, v in report['counts'].items())})",
         f"- Dropped by span validation before the run: {len(dropped)}",
         f"- Wall time: {meta['seconds']:.0f}s", "",
         "## Overall (answerable questions)", "",
         "| config | recall@1 | recall@5 | recall@10 | MRR@10 | nDCG@10 |",
         "| --- | --- | --- | --- | --- | --- |"]
    for config, e in s.items():
        o = e["overall"]
        L.append(f"| {config} | {_fmt(o['recall@1'], True)} | {_fmt(o['recall@5'], True)} | "
                 f"{_fmt(o['recall@10'], True)} | {_fmt(o['mrr'])} | {_fmt(o['ndcg@10'])} |")
    L += ["", "## Per slice", ""]
    for metric, label, pct in (("recall@5", "recall@5", True), ("mrr", "MRR@10", False), ("ndcg@10", "nDCG@10", False)):
        header = " | ".join(f"{sl} (n={report['counts'].get(sl, 0)})" for sl in SLICES)
        L += [f"### {label}", "", f"| config | {header} |", "| --- |" + " --- |" * len(SLICES)]
        for config, e in s.items():
            L.append(f"| {config} | " + " | ".join(_fmt(e["slices"][sl].get(metric), pct) for sl in SLICES) + " |")
        L.append("")
    L += ["## Unanswerable questions", "",
          "Cross-encoder top-1 score (higher = more confident a chunk answers the question). "
          "AUROC: how well that score separates answerable from unanswerable questions (0.5 = chance).", "",
          "| config | mean top-1 (answerable) | mean top-1 (unanswerable) | max top-1 (unanswerable) "
          "| answerable at or below that max | AUROC |",
          "| --- | --- | --- | --- | --- | --- |"]
    for config, e in s.items():
        u = e.get("unanswerable")
        if u:
            L.append(f"| {config} | {_fmt(u['mean_top1_score_answerable'])} | "
                     f"{_fmt(u['mean_top1_score_unanswerable'])} | "
                     f"{_fmt(u['max_top1_score_unanswerable'])} | {u['answerable_below_max_unanswerable']} of "
                     f"{report['num_answerable']} | {_fmt(u['auroc'])} |")
    L += ["", "## Misses (no relevant chunk in the top 10)", ""]
    for config, e in s.items():
        L.append(f"- {config} ({len(e['misses@10'])}): {', '.join(e['misses@10']) or 'none'}")
    L += ["", "## Dropped questions", ""]
    if dropped:
        L += [f"- `{d['id']}` ({d.get('slice')}): {d['reason']}" for d in dropped]
    else:
        L.append("None.")
    notes = [q for q in items if q.get("note")]
    if notes:
        L += ["", "Added after validation, before any retrieval run:", ""]
        L += [f"- `{q['id']}` ({q['slice']}): {q['note']}" for q in notes]
    L.append("")
    return "\n".join(L)


def check_thresholds(summary: dict, thresholds: dict) -> list[str]:
    failures = []
    for config, wanted in thresholds.items():
        if config.startswith("_"):
            continue
        overall = summary.get(config, {}).get("overall")
        if overall is None:
            failures.append(f"{config}: not evaluated")
            continue
        for metric, minimum in wanted.items():
            actual = overall.get(metric)
            if actual is None:
                failures.append(f"{config}: metric {metric!r} not computed")
            elif actual < minimum:
                failures.append(f"{config}: {metric} = {actual:.4f} < threshold {minimum:.4f}")
    return failures


def thresholds_from(summary: dict, margin: float, note: str) -> dict:
    """Each threshold = measured value - margin, rounded down to 2 decimals."""
    out = {"_comment": note}
    for config, e in summary.items():
        out[config] = {m: max(0.0, math.floor((e["overall"][m] - margin) * 100) / 100) for m in THRESHOLD_METRICS}
    return out


def write_thresholds(summary: dict, margin: float, date: str) -> None:
    note = (f"CI fails if any metric drops below these. Each = value measured {date} UTC "
            f"(see eval/RESULTS.md) minus {margin}, rounded down to 2 decimals.")
    THRESHOLDS_PATH.write_text(json.dumps(thresholds_from(summary, margin, note), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {THRESHOLDS_PATH.name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data")
    parser.add_argument("--validate-only", action="store_true", help="check answer spans and exit (no models)")
    parser.add_argument("--prune-invalid", action="store_true",
                        help="move questions that fail validation to eval/dropped_questions.json, then exit")
    parser.add_argument("--base-url", help="evaluate a running API instead of in-process retrieval")
    parser.add_argument("--api-key", default=os.getenv("HRAG_API_KEY", ""))
    parser.add_argument("--owner-prefix", help="HTTP mode: owner_id the eval PDFs were ingested under")
    parser.add_argument("--check-thresholds", action="store_true")
    parser.add_argument("--write-thresholds", type=float, metavar="MARGIN",
                        help="rewrite eval/thresholds.json as measured value - MARGIN")
    parser.add_argument("--no-save", action="store_true", help="don't overwrite eval/eval_results.json / RESULTS.md")
    parser.add_argument("--render-only", action="store_true",
                        help="rebuild RESULTS.md (and --write-thresholds) from the saved "
                             "eval_results.json; no retrieval")
    args = parser.parse_args(argv)

    items = json.loads(EVAL_SET_PATH.read_text(encoding="utf-8"))
    dropped = json.loads(DROPPED_PATH.read_text(encoding="utf-8")) if DROPPED_PATH.exists() else []
    if args.render_only:
        saved = json.loads(RESULTS_JSON_PATH.read_text(encoding="utf-8"))
        meta = saved.pop("meta")
        RESULTS_MD_PATH.write_text(render_markdown(saved, meta, dropped, items), encoding="utf-8")
        print(f"rebuilt {RESULTS_MD_PATH.name} from {RESULTS_JSON_PATH.name} (run of {meta['date']} UTC)")
        if args.write_thresholds is not None:
            write_thresholds(saved["summary"], args.write_thresholds, meta["date"])
        return 0

    chunks = load_corpus_chunks(args.data_dir)
    failures = validate_eval_set(items, chunks)

    if args.prune_invalid:
        bad = {f["id"] for f in failures}
        kept = [q for q in items if q["id"] not in bad]
        previous = json.loads(DROPPED_PATH.read_text(encoding="utf-8")) if DROPPED_PATH.exists() else []
        DROPPED_PATH.write_text(json.dumps(previous + failures, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        EVAL_SET_PATH.write_text(json.dumps(kept, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for f in failures:
            print(f"DROPPED {f['id']}: {f['reason']}")
        print(f"kept {len(kept)} of {len(items)} questions")
        return 0
    if failures:
        for f in failures:
            print(f"INVALID {f['id']}: {f['reason']}")
        print(f"{len(failures)} question(s) fail validation; fix the corpus/chunking or run --prune-invalid")
        return 1
    print(f"all {len(items)} questions valid against {len(chunks)} chunks")
    if args.validate_only:
        return 0

    if args.base_url:
        if not args.api_key:
            parser.error("--base-url needs an API key: pass --api-key or set HRAG_API_KEY")
        retriever = HttpRetriever(args.base_url, args.api_key, args.owner_prefix)
    else:
        retriever = InProcessRetriever(args.data_dir)

    started = time.perf_counter()
    report = run_eval(retriever, items)
    seconds = time.perf_counter() - started
    for config, e in report["summary"].items():
        o = e["overall"]
        print(f"{config:14s} " + "  ".join(f"{m}={o[m]:.3f}" for m in METRICS))

    from config import (
        CHUNK_OVERLAP_TOKENS,
        CHUNK_SIZE_TOKENS,
        EMBEDDING_MODEL_NAME,
        FUSION_CANDIDATE_POOL,
        RERANK_TOP_N,
        RERANKER_MODEL_NAME,
        RRF_K,
    )

    meta = {"date": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
            "num_pdfs": len(list(args.data_dir.glob("*.pdf"))), "num_chunks": len(chunks),
            "chunk_size": CHUNK_SIZE_TOKENS, "chunk_overlap": CHUNK_OVERLAP_TOKENS,
            "embedder": EMBEDDING_MODEL_NAME, "reranker": RERANKER_MODEL_NAME, "rrf_k": RRF_K,
            "pool": FUSION_CANDIDATE_POOL, "rerank_n": RERANK_TOP_N, "seconds": seconds,
            "mode": "http" if args.base_url else "in-process"}
    if not args.no_save:
        RESULTS_JSON_PATH.write_text(json.dumps({"meta": meta, **report}, indent=2) + "\n", encoding="utf-8")
        RESULTS_MD_PATH.write_text(render_markdown(report, meta, dropped, items), encoding="utf-8")
        print(f"wrote {RESULTS_JSON_PATH.name} and {RESULTS_MD_PATH.name}")

    if args.write_thresholds is not None:
        write_thresholds(report["summary"], args.write_thresholds, meta["date"])

    if args.check_thresholds:
        thresholds = json.loads(THRESHOLDS_PATH.read_text(encoding="utf-8"))
        failed = check_thresholds(report["summary"], thresholds)
        for failure in failed:
            print(f"THRESHOLD FAILED: {failure}")
        if failed:
            return 1
        print("all thresholds met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
