from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from .models import BookJob, Segment
from .platform_config import PlatformSettings
from .platform_db import PlatformDatabase, TranslationJob
from .rag import RagService


def run_rag_evaluation(cases_path: Path, output_path: Path) -> dict[str, object]:
    suite = json.loads(cases_path.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="rag-eval-") as temporary:
        temp = Path(temporary)
        settings = PlatformSettings(
            root=temp,
            database_url=f"sqlite:///{(temp / 'eval.db').as_posix()}",
            redis_url=None,
            api_key=None,
            max_upload_bytes=1_000_000,
            rag_embedding_dim=256,
            rag_default_top_k=5,
        )
        database = PlatformDatabase(settings)
        database.initialize()
        with database.session() as session:
            session.add(TranslationJob(
                id="rag-eval", original_name="rag-eval.pdf", source_path="rag-eval.pdf",
                source_sha256="0" * 64, target_language="Vietnamese", status="succeeded",
                final_ready=True, rag_status="indexing",
            ))
        segments = [
            Segment(
                id=item["segment_id"], page_number=item["page"],
                source_text=item["source"], translated_text=item["translation"],
                qa_status="pass",
            )
            for item in suite["documents"]
        ]
        book = BookJob(
            source_path="rag-eval.pdf", source_language="English",
            target_language="Vietnamese", total_pages=len(suite["documents"]),
            extracted_pages=len(suite["documents"]),
            segments=segments,
        )
        rag = RagService(database)
        rag.index_job("rag-eval", book)
        results = []
        recalls: list[float] = []
        reciprocal_ranks: list[float] = []
        for case in suite["queries"]:
            passages = rag.retrieve(
                case["question"], job_id="rag-eval", top_k=int(case.get("top_k", 5))
            )
            retrieved = [item.segment_id for item in passages]
            relevant = set(case["relevant_segment_ids"])
            recall = len(relevant.intersection(retrieved)) / len(relevant)
            first_rank = next(
                (index for index, segment_id in enumerate(retrieved, start=1)
                 if segment_id in relevant), None
            )
            reciprocal_rank = 1.0 / first_rank if first_rank else 0.0
            recalls.append(recall)
            reciprocal_ranks.append(reciprocal_rank)
            results.append({
                "id": case["id"],
                "retrieved": retrieved,
                "relevant": sorted(relevant),
                "recall_at_k": recall,
                "reciprocal_rank": reciprocal_rank,
            })
        mean_recall = sum(recalls) / len(recalls) if recalls else 0.0
        mean_rr = sum(reciprocal_ranks) / len(reciprocal_ranks) if reciprocal_ranks else 0.0
        thresholds = suite.get("thresholds", {})
        passed = (
            mean_recall >= float(thresholds.get("mean_recall_at_k", 0.0))
            and mean_rr >= float(thresholds.get("mean_reciprocal_rank", 0.0))
        )
        report = {
            "suite": cases_path.name,
            "provider": rag.provider.provider_id,
            "model": rag.provider.model_id,
            "queries": len(results),
            "mean_recall_at_k": mean_recall,
            "mean_reciprocal_rank": mean_rr,
            "thresholds": thresholds,
            "passed": passed,
            "results": results,
        }
        database.engine.dispose()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run offline RAG retrieval regression eval")
    parser.add_argument("--cases", type=Path, default=None)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    cases = (args.cases or root / "evals" / "rag_retrieval.json").resolve()
    report = run_rag_evaluation(cases, root / "outputs" / "rag-eval-report.json")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
