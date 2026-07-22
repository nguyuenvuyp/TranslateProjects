from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path

import pymupdf

from .config import Settings
from .demo import DemoLLMClient, create_demo_pdf
from .evaluation import run_evaluation
from .harness import HarnessPolicy, HarnessRuntime, JsonlTracer
from .models import BookJob
from .operations import DeadLetterStore, DocumentRunLock, PageManifestStore
from .pipeline import TranslationPipeline, inspect_document
from .render import render_bilingual_pdf, render_docx, render_markdown
from .reconstruct import reconstruct_pdf
from .release import build_release_report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Observable, resumable translation agent harness")
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser("inspect", help="Inspect and segment a PDF offline")
    inspect_parser.add_argument("input", type=Path)

    translate_parser = subparsers.add_parser("translate", help="Translate a PDF")
    translate_parser.add_argument("input", type=Path)
    translate_parser.add_argument(
        "--max-segments",
        type=int,
        default=None,
        help="Translate only N pending segments for a low-cost POC run",
    )
    translate_parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Build an isolated POC and translate all prose on the first N source pages",
    )
    translate_parser.add_argument(
        "--pages",
        type=int,
        nargs="+",
        default=None,
        help="Build an isolated POC and translate all prose on specific source pages",
    )
    translate_parser.add_argument(
        "-s",
        "--source-language",
        type=str,
        default=None,
        help="Source language of the document (defaults to SOURCE_LANGUAGE in .env)",
    )
    translate_parser.add_argument(
        "-t",
        "--target-language",
        type=str,
        default=None,
        help="Target language for translation (defaults to TARGET_LANGUAGE in .env)",
    )
    subparsers.add_parser("demo", help="Run an offline end-to-end harness demo with injected failure")
    eval_parser = subparsers.add_parser("eval", help="Run the deterministic regression suite")
    eval_parser.add_argument("--cases", type=Path, default=None)

    status_parser = subparsers.add_parser("status", help="Show checkpoint and review status")
    status_parser.add_argument("input", type=Path)
    status_parser.add_argument("--pages", action="store_true", help="Include exceptional page details")

    dead_parser = subparsers.add_parser("dead-letters", help="Show failed/fallback work items")
    dead_parser.add_argument("input", type=Path)
    dead_parser.add_argument("--all", action="store_true", help="Include resolved items")

    review_parser = subparsers.add_parser("review", help="Approve or reject a QA review segment")
    review_parser.add_argument("input", type=Path)
    review_parser.add_argument("segment_id")
    review_parser.add_argument("action", choices=["approve", "reject"])

    review_page_parser = subparsers.add_parser(
        "review-page", help="Approve or reject all pending segments on one page"
    )
    review_page_parser.add_argument("input", type=Path)
    review_page_parser.add_argument("page_number", type=int)
    review_page_parser.add_argument("action", choices=["approve", "reject"])

    retry_page_parser = subparsers.add_parser(
        "retry-page", help="Retry OCR/Vision for one dead-letter page"
    )
    retry_page_parser.add_argument("input", type=Path)
    retry_page_parser.add_argument("page_number", type=int)
    return parser


def _state_path(root: Path, source: Path) -> Path:
    return root / ".work" / source.stem / "state.json"


def _load_job(root: Path, source: Path) -> tuple[BookJob, Path]:
    path = _state_path(root, source)
    if not path.exists():
        raise SystemExit(f"Checkpoint does not exist: {path}")
    return BookJob.model_validate_json(path.read_text(encoding="utf-8")), path


def _save_job_atomic(job: BookJob, path: Path) -> None:
    temp = path.with_suffix(".json.tmp")
    temp.write_text(job.model_dump_json(indent=2), encoding="utf-8")
    temp.replace(path)


def _selected_pages_pdf(root: Path, source: Path, pages: list[int]) -> Path:
    """Create a stable isolated input so sparse-page POCs have independent state."""
    ordered = list(dict.fromkeys(pages))
    with pymupdf.open(source) as original:
        total = len(original)
        invalid = [page for page in ordered if not 1 <= page <= total]
        if invalid:
            raise SystemExit(f"Pages must be between 1 and {total}: {invalid}")
        if len(ordered) > 3 and ordered == list(range(ordered[0], ordered[-1] + 1)):
            label = f"{ordered[0]:04d}-to-{ordered[-1]:04d}"
        else:
            label = "-".join(f"{page:04d}" for page in ordered)
            if len(label) > 40:
                import hashlib
                digest = hashlib.sha256(label.encode()).hexdigest()[:8]
                label = f"{ordered[0]:04d}-to-{ordered[-1]:04d}-{digest}"
        destination = root / ".work" / "selected-page-inputs" / f"{source.stem}.pages-{label}.pdf"
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".tmp.pdf")
        subset = pymupdf.open()
        try:
            for page_number in ordered:
                subset.insert_pdf(original, from_page=page_number - 1, to_page=page_number - 1)
            subset.set_metadata({
                **original.metadata,
                "subject": f"Selected source pages: {', '.join(map(str, ordered))}",
            })
            subset.save(temporary, garbage=4, deflate=True)
        finally:
            subset.close()
        temporary.replace(destination)
    return destination


def _isolated_translation_source(
    root: Path,
    source: Path,
    *,
    pages: list[int] | None,
    max_pages: int | None,
) -> Path:
    if pages and max_pages is not None:
        raise SystemExit("Use either --pages or --max-pages, not both.")
    selected = pages
    if max_pages is not None:
        if max_pages < 1:
            raise SystemExit("--max-pages must be at least 1.")
        selected = list(range(1, max_pages + 1))
    return _selected_pages_pdf(root, source, selected) if selected else source


def _print_translation_outcome(root: Path, source: Path) -> None:
    release_path = root / "outputs" / f"{source.stem}.release-report.json"
    if not release_path.is_file():
        print("Run completed, but no release report was produced.")
        return
    release = json.loads(release_path.read_text(encoding="utf-8"))
    violations = int(release.get("violation_count", 0))
    if release.get("final_ready") is True:
        print("Run completed successfully; release gate PASSED (final_ready=true).")
    else:
        print(
            "Run completed without a runtime crash, but release gate BLOCKED delivery "
            f"({violations} violation(s), final_ready=false)."
        )


def _render_reviewed(job: BookJob, root: Path, source: Path) -> None:
    output = root / "outputs"
    output.mkdir(parents=True, exist_ok=True)
    markdown = render_markdown(job, output / f"{source.stem}.bilingual.md")
    docx = render_docx(job, output / f"{source.stem}.bilingual.docx")
    if any(segment.bbox for segment in job.segments):
        pdf, render_report = reconstruct_pdf(
            job, output / f"{source.stem}.bilingual.pdf",
            output / f"{source.stem}.render-report.json")
    else:
        pdf = render_bilingual_pdf(job, output / f"{source.stem}.bilingual.pdf")
        render_report = None
    build_release_report(
        job, output / f"{source.stem}.release-report.json",
        outputs={"markdown": str(markdown), "docx": str(docx), "pdf": str(pdf)},
        render_report=render_report,
    )


def main() -> None:
    args = _parser().parse_args()
    root = Path(__file__).resolve().parent.parent
    if args.command == "demo":
        source = create_demo_pdf(root / ".demo" / "harness-demo.pdf")
        demo_state = root / ".work" / source.stem / "state.json"
        demo_trace = root / ".demo" / "harness-events.jsonl"
        demo_state.unlink(missing_ok=True)
        demo_trace.unlink(missing_ok=True)
        settings = Settings(api_key="", model="offline-demo", source_language="English",
                            target_language="Vietnamese", max_segment_chars=4500,
                            max_model_calls=20, max_input_chars=200_000,
                            max_retries=2, retry_base_seconds=0.0)
        runtime = HarnessRuntime(JsonlTracer(demo_trace),
                                 HarnessPolicy(max_model_calls=20, max_input_chars=200_000,
                                               max_retries=2, retry_base_seconds=0.0),
                                 run_id="offline-demo")
        with DocumentRunLock(root / ".work" / source.stem / "run.lock"):
            TranslationPipeline(settings, root, llm=DemoLLMClient(), runtime=runtime).run(
                source, max_segments=3
            )
        print(json.dumps(runtime.summary(), indent=2))
        return
    if args.command == "eval":
        cases = (args.cases or root / "evals" / "fidelity.json").resolve()
        report = run_evaluation(cases, root / "outputs" / "eval-report.json")
        print(json.dumps(report, ensure_ascii=False, indent=2))
        raise SystemExit(0 if report["failed"] == 0 else 1)

    source = args.input.resolve()
    if not source.exists():
        raise SystemExit(f"Input file does not exist: {source}")
    if source.suffix.lower() != ".pdf":
        raise SystemExit("Only PDF input is currently supported.")

    if args.command == "status":
        job, _ = _load_job(root, source)
        job_dir = root / ".work" / source.stem
        manifest_store = PageManifestStore(
            job_dir / "page-manifest.json", source, job.total_pages
        )
        manifest = manifest_store.sync_workspace(job_dir, job, persist=False)
        result = {
            "source": job.source_path,
            "segments": len(job.segments),
            "translated": sum(bool(s.translated_text) for s in job.segments),
            "qa_pass": sum(s.qa_status == "pass" for s in job.segments),
            "pending_review": [s.id for s in job.segments if s.review_status == "pending"],
            "approved": sum(s.review_status == "approved" for s in job.segments),
            "rejected": sum(s.review_status == "rejected" for s in job.segments),
            "math_assets": len(job.math_assets),
            "math_latex_verified": sum(
                item.recognition_status == "verified_latex" for item in job.math_assets
            ),
            "math_recognition_review": sum(
                item.recognition_status == "review" for item in job.math_assets
            ),
            "mixed_latex_segments": sum(
                item.contains_inline_latex for item in job.segments
            ),
            "page_progress": manifest_store.summary(manifest),
        }
        release_path = root / "outputs" / f"{source.stem}.release-report.json"
        if release_path.exists():
            release = json.loads(release_path.read_text(encoding="utf-8"))
            result["release"] = {
                "final_ready": release.get("final_ready", False),
                "violation_count": release.get("violation_count", 0),
            }
        if args.pages:
            result["exception_pages"] = [
                record.model_dump(mode="json") for record in manifest.pages.values()
                if record.extraction_status in {"ocr_fallback", "failed"}
                or record.pending_review
            ]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == "dead-letters":
        job_dir = root / ".work" / source.stem
        store = DeadLetterStore(job_dir / "dead-letters.json")
        state_path = _state_path(root, source)
        cache_name = "pages-layout-ocr-v1"
        if state_path.exists():
            checkpoint = BookJob.model_validate_json(state_path.read_text(encoding="utf-8"))
            cache_name = f"pages-{checkpoint.extractor_version}"
        snapshot = store.snapshot_with_markers(job_dir / cache_name)
        items = snapshot if args.all else [item for item in snapshot if item.status != "resolved"]
        print(json.dumps([item.model_dump(mode="json") for item in items],
                         ensure_ascii=False, indent=2))
        return
    if args.command == "review":
        lock_path = root / ".work" / source.stem / "run.lock"
        with DocumentRunLock(lock_path):
            job, state_path = _load_job(root, source)
            segment = next((item for item in job.segments if item.id == args.segment_id), None)
            if segment is None:
                raise SystemExit(f"Unknown segment: {args.segment_id}")
            if segment.review_status != "pending":
                raise SystemExit(f"Segment is not pending review: {segment.review_status}")
            segment.review_status = "approved" if args.action == "approve" else "rejected"
            _save_job_atomic(job, state_path)
            _render_reviewed(job, root, source)
            if args.action == "approve" and not any(
                item.page_number == segment.page_number
                and item.review_status in {"pending", "rejected"}
                for item in job.segments
            ):
                DeadLetterStore(
                    root / ".work" / source.stem / "dead-letters.json"
                ).resolve_page(segment.page_number)
        print(f"{segment.id}: {segment.review_status}; outputs rendered again.")
        return
    if args.command == "review-page":
        lock_path = root / ".work" / source.stem / "run.lock"
        with DocumentRunLock(lock_path):
            job, state_path = _load_job(root, source)
            pending = [item for item in job.segments
                       if item.page_number == args.page_number and item.review_status == "pending"]
            if not pending:
                raise SystemExit(f"No pending segments on page {args.page_number}.")
            status = "approved" if args.action == "approve" else "rejected"
            for segment in pending:
                segment.review_status = status
            _save_job_atomic(job, state_path)
            if status == "approved":
                DeadLetterStore(
                    root / ".work" / source.stem / "dead-letters.json"
                ).resolve_page(args.page_number)
            _render_reviewed(job, root, source)
        print(f"Page {args.page_number}: {len(pending)} segment(s) {status}; outputs rendered again.")
        return
    if args.command == "retry-page":
        settings = Settings.load(require_key=True)
        lock_path = root / ".work" / source.stem / "run.lock"
        with DocumentRunLock(lock_path):
            result = TranslationPipeline(settings, root).retry_ocr_page(
                source, args.page_number
            )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == "inspect":
        settings = Settings.load(require_key=False)
        print(json.dumps(inspect_document(source, settings.max_segment_chars), indent=2, ensure_ascii=False))
        return

    settings = Settings.load(require_key=True)
    if hasattr(args, "source_language") and args.source_language:
        settings = replace(settings, source_language=args.source_language.strip())
    if hasattr(args, "target_language") and args.target_language:
        settings = replace(settings, target_language=args.target_language.strip())
    source = _isolated_translation_source(
        root, source, pages=args.pages, max_pages=args.max_pages
    )
    if args.pages or args.max_pages is not None:
        print(f"Selected-page POC input: {source}")
    lock_path = root / ".work" / source.stem / "run.lock"
    with DocumentRunLock(lock_path):
        TranslationPipeline(settings, root).run(
            source, max_segments=args.max_segments, max_pages=None
        )
    _print_translation_outcome(root, source)
