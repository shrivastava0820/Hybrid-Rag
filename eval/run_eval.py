"""Retrieval eval: recall@k and MRR for vector-only and hybrid retrieval.

Two ways to run it:

1. In-process (default; what CI runs). No server, no API key, no LLM, no
   secrets: ingests the PDFs in --data-dir into a throwaway SQLite database
   and an in-memory Qdrant, then calls the retrieval functions directly.

       python eval/run_eval.py --mode all --check-thresholds

2. Against a running API (--base-url), e.g. to evaluate a deployment. The
   eval PDFs must already be ingested for the key's owner. Answer generation
   happens server-side; only `sources` are scored. Start the server with
   LLM_PROVIDER=mock to avoid spending LLM quota.

       python eval/run_eval.py --base-url http://127.0.0.1:8000 --api-key ...

Metrics (each question has exactly one relevant chunk):
- recall@k: fraction of questions whose expected chunk is in the top k
- MRR:      mean of 1/rank of the expected chunk (0 when not in the top k)

--check-thresholds exits non-zero if any metric falls below eval/thresholds.json.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

EVAL_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVAL_DIR.parent
EVAL_SET_PATH = EVAL_DIR / "eval_set.json"
THRESHOLDS_PATH = EVAL_DIR / "thresholds.json"
RESULTS_JSON_PATH = EVAL_DIR / "eval_results.json"
RESULTS_MD_PATH = EVAL_DIR / "eval_results.md"
EVAL_OWNER = "eval"
MODES = ("vector", "hybrid")


def score(per_question: list[dict], top_k: int) -> dict:
    """recall@k and MRR from per-question 1-based ranks (None = not retrieved)."""
    n = len(per_question)
    ranks = [q["rank"] for q in per_question]
    return {
        f"recall@{top_k}": sum(r is not None and r <= top_k for r in ranks) / n,
        "mrr": sum(1.0 / r for r in ranks if r is not None and r <= top_k) / n,
    }


def _rank(expected: str, retrieved: list[str]) -> int | None:
    return retrieved.index(expected) + 1 if expected in retrieved else None


# --- in-process backend --------------------------------------------------------


class InProcessRetriever:
    """Builds a private index from the PDFs and queries retrieval.py directly."""

    def __init__(self, data_dir: Path) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rag-eval-")
        os.environ["DATABASE_URL"] = f"sqlite:///{Path(self._tmp.name, 'eval.db').as_posix()}"
        os.environ["DATA_DIR"] = str(data_dir)
        sys.path.insert(0, str(REPO_ROOT / "src"))

        from qdrant_client import QdrantClient

        import db
        import embeddings
        import index_sync
        import ingest_pipeline
        import retrieval
        import vectorstore

        self._retrieval = retrieval
        qdrant = QdrantClient(location=":memory:")
        vectorstore.get_client = lambda: qdrant  # one shared in-memory instance

        db.init_db()
        model = embeddings.load_embedding_model()
        retrieval._model = model  # load the embedder once for ingest + queries

        pdfs = sorted(data_dir.glob("*.pdf"))
        if not pdfs:
            raise SystemExit(f"no PDFs found in {data_dir}")
        started = time.perf_counter()
        for pdf in pdfs:
            summary = ingest_pipeline.ingest_document(pdf, model=model, owner_id=EVAL_OWNER)
            print(f"ingested {summary['source']}: {summary['pages']} pages, {summary['chunks']} chunks")
        print(f"indexing took {time.perf_counter() - started:.1f}s")
        index_sync.rebuild()

    def retrieve(self, question: str, mode: str, top_k: int) -> list[str]:
        fn = self._retrieval.retrieve_vector if mode == "vector" else self._retrieval.retrieve_hybrid
        return [c["chunk_id"] for c in fn(question, top_k=top_k, owner_id=EVAL_OWNER)]

    @staticmethod
    def expected_id(chunk_id: str) -> str:
        return f"{EVAL_OWNER}:{chunk_id}"


class HttpRetriever:
    def __init__(self, base_url: str, api_key: str, owner_prefix: str | None) -> None:
        import requests

        self._requests = requests
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.owner_prefix = owner_prefix

    def retrieve(self, question: str, mode: str, top_k: int) -> list[str]:
        response = self._requests.post(
            f"{self.base_url}/ask",
            json={"question": question, "mode": mode, "top_k": top_k},
            headers={"X-API-Key": self.api_key},
            timeout=300,
        )
        response.raise_for_status()
        return [s["chunk_id"] for s in response.json()["sources"]]

    def expected_id(self, chunk_id: str) -> str:
        return f"{self.owner_prefix}:{chunk_id}" if self.owner_prefix else chunk_id


# --- run + report --------------------------------------------------------------


def run_eval(retriever, mode: str, top_k: int) -> dict:
    eval_set = json.loads(EVAL_SET_PATH.read_text(encoding="utf-8"))
    per_question = []
    for item in eval_set:
        expected = retriever.expected_id(item["expected_chunk_id"])
        retrieved = retriever.retrieve(item["question"], mode, top_k)
        per_question.append(
            {
                "id": item["id"],
                "question": item["question"],
                "expected_chunk_id": expected,
                "retrieved_chunk_ids": retrieved,
                "rank": _rank(expected, retrieved),
            }
        )
    return {"mode": mode, "top_k": top_k, "num_questions": len(per_question),
            "metrics": score(per_question, top_k), "results": per_question}


def save_results(runs: list[dict]) -> None:
    RESULTS_JSON_PATH.write_text(json.dumps({r["mode"]: r for r in runs}, indent=2), encoding="utf-8")
    lines = ["# Eval results: vector-only vs. hybrid", "",
             "| mode | top_k | questions | recall@k | MRR |", "| --- | --- | --- | --- | --- |"]
    for r in runs:
        m = r["metrics"]
        lines.append(f"| {r['mode']} | {r['top_k']} | {r['num_questions']} | "
                     f"{m[f'recall@{r['top_k']}']:.2%} | {m['mrr']:.3f} |")
    RESULTS_MD_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def check_thresholds(runs: list[dict], thresholds: dict) -> list[str]:
    failures = []
    for r in runs:
        for metric, minimum in thresholds.get(r["mode"], {}).items():
            actual = r["metrics"].get(metric)
            if actual is None:
                failures.append(f"{r['mode']}: metric {metric!r} not computed (top_k={r['top_k']})")
            elif actual < minimum:
                failures.append(f"{r['mode']}: {metric} = {actual:.4f} < threshold {minimum:.4f}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=[*MODES, "all"], default="all")
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--data-dir", type=Path, default=REPO_ROOT / "data")
    parser.add_argument("--base-url", help="evaluate a running API instead of in-process retrieval")
    parser.add_argument("--api-key", default=os.getenv("HRAG_API_KEY", ""))
    parser.add_argument("--owner-prefix", help="HTTP mode: owner_id the eval PDFs were ingested under")
    parser.add_argument("--check-thresholds", action="store_true")
    parser.add_argument("--no-save", action="store_true", help="don't overwrite eval/eval_results.*")
    args = parser.parse_args(argv)

    if args.base_url:
        if not args.api_key:
            parser.error("--base-url needs an API key: pass --api-key or set HRAG_API_KEY")
        retriever = HttpRetriever(args.base_url, args.api_key, args.owner_prefix)
    else:
        retriever = InProcessRetriever(args.data_dir)

    modes = MODES if args.mode == "all" else (args.mode,)
    runs = [run_eval(retriever, mode, args.top_k) for mode in modes]
    for r in runs:
        metrics = ", ".join(f"{k}={v:.4f}" for k, v in r["metrics"].items())
        misses = [q["id"] for q in r["results"] if q["rank"] is None]
        print(f"mode={r['mode']} top_k={r['top_k']} n={r['num_questions']} {metrics} misses={misses}")
    if not args.no_save:
        save_results(runs)

    if args.check_thresholds:
        thresholds = json.loads(THRESHOLDS_PATH.read_text(encoding="utf-8"))
        failures = check_thresholds(runs, thresholds)
        for failure in failures:
            print(f"THRESHOLD FAILED: {failure}")
        if failures:
            return 1
        print("all thresholds met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
