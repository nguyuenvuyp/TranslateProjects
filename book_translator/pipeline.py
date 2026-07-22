from __future__ import annotations

import json
import re
import shutil
from statistics import median
from pathlib import Path
from typing import Any, Callable

import pymupdf

from .agents import (
    BookAnalyzerAgent,
    FormulaTranscriberAgent,
    GlossaryAgent,
    LanguageEditorAgent,
    QAAgent,
    TranslatorAgent,
    VisionTranscriberAgent,
)
from .config import Settings
from .document import (
    EXTRACTOR_OCR_VERSION,
    EXTRACTOR_TEXT_VERSION,
    extract_pdf,
    extract_layout_segments,
    looks_like_math_block,
    pdf_page_count,
    pdf_requires_ocr,
    segment_pages,
)
from .hybrid import EXTRACTOR_HYBRID_VERSION, extract_hybrid_document, extract_hybrid_page
from .formula import (
    apply_formula_recognition,
    build_formula_contact_sheet,
    validate_mixed_mathtext,
)
from .llm import VertexExpressClient
from .harness import HarnessPolicy, HarnessRuntime, JsonlTracer
from .models import BookJob, Segment
from .operations import DeadLetterStore, PageManifestStore
from .render import render_bilingual_pdf, render_docx, render_markdown
from .reconstruct import _font, _measured_height, _style, reconstruct_pdf
from .release import build_release_report


def _source_pdf_font_size(
    source_path: str,
    page_number: int,
    bbox: tuple[float, float, float, float],
) -> float:
    """Recover mixed-row font size from source PDF spans, not OCR crop height."""
    if not Path(source_path).exists():
        return 10.0
    try:
        document = pymupdf.open(source_path)
    except (OSError, pymupdf.FileDataError):
        return 10.0
    try:
        if not 1 <= page_number <= len(document):
            return 10.0
        page = document[page_number - 1]
        target = pymupdf.Rect(*bbox)
        page_sizes: list[float] = []
        local_sizes: list[float] = []
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    size = float(span.get("size", 0.0))
                    rect = pymupdf.Rect(span.get("bbox", (0, 0, 0, 0)))
                    if rect.is_empty:
                        continue
                    # Some generated PDFs encode text with a tiny font size plus
                    # a large text matrix. The visible span height remains
                    # reliable even though span["size"] can be near zero.
                    if size <= 0 or size < rect.height * 0.25:
                        size = rect.height * 0.85
                    page_sizes.append(size)
                    intersection = rect & target
                    if (
                        not intersection.is_empty
                        and intersection.get_area() / max(rect.get_area(), 0.001) >= 0.2
                    ):
                        local_sizes.append(size)
        estimate = median(local_sizes or page_sizes or [10.0])
        return max(6.0, min(18.0, float(estimate)))
    finally:
        document.close()


def _is_recovered_segment_duplicate(
    existing: Segment,
    recovered_bbox: tuple[float, float, float, float],
    recovered_text: str,
) -> bool:
    """Detect OCR prose duplicated inside a vision-recovered mixed row."""
    if not existing.bbox:
        return False
    existing_rect = pymupdf.Rect(*existing.bbox)
    recovered_rect = pymupdf.Rect(*recovered_bbox)
    intersection = existing_rect & recovered_rect
    if (
        intersection.is_empty
        or intersection.get_area() / max(existing_rect.get_area(), 0.001) < 0.7
    ):
        return False
    existing_tokens = set(re.findall(r"[A-Za-z]{2,}", existing.source_text.lower()))
    recovered_tokens = set(re.findall(r"[A-Za-z]{2,}", recovered_text.lower()))
    if not existing_tokens:
        return False
    return len(existing_tokens & recovered_tokens) / len(existing_tokens) >= 0.6


class TranslationPipeline:
    def __init__(self, settings: Settings, root: Path, *, llm: Any | None = None,
                 runtime: HarnessRuntime | None = None,
                 progress_callback: Callable[[str, int, int], None] | None = None):
        self.settings = settings
        self.root = root
        llm = llm or VertexExpressClient(settings)
        self.llm = llm
        self.runtime = runtime or HarnessRuntime(
            JsonlTracer(root / ".work" / "harness-events.jsonl"),
            HarnessPolicy(max_model_calls=settings.max_model_calls,
                          max_input_chars=settings.max_input_chars,
                          max_retries=settings.max_retries,
                          retry_base_seconds=settings.retry_base_seconds,
                          circuit_failure_threshold=settings.circuit_failure_threshold,
                          circuit_cooldown_seconds=settings.circuit_cooldown_seconds),
        )
        self.analyzer = BookAnalyzerAgent(llm)
        self.glossary_agent = GlossaryAgent(llm)
        self.translator = TranslatorAgent(llm)
        self.editor = LanguageEditorAgent(llm)
        self.qa = QAAgent(llm)
        self.vision_transcriber = VisionTranscriberAgent(llm)
        self.formula_transcriber = FormulaTranscriberAgent(llm)
        self._active_job_dir: Path | None = None
        self._manifest: PageManifestStore | None = None
        self._dead_letters: DeadLetterStore | None = None
        self._progress_callback = progress_callback

    def _progress(self, stage: str, current: int, total: int) -> None:
        if self._progress_callback is not None:
            self._progress_callback(stage, current, total)

    def _job_dir(self, source: Path) -> Path:
        return self.root / ".work" / source.stem

    def _configure_control_plane(self, source: Path) -> None:
        self._active_job_dir = self._job_dir(source)
        total_pages = pdf_page_count(source)
        self._manifest = PageManifestStore(
            self._active_job_dir / "page-manifest.json", source, total_pages
        )
        self._dead_letters = DeadLetterStore(self._active_job_dir / "dead-letters.json")

    def _save(self, job: BookJob, state_path: Path) -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = state_path.with_suffix(".json.tmp")
        temp.write_text(job.model_dump_json(indent=2), encoding="utf-8")
        temp.replace(state_path)

    def _invoke(self, agent: Any, operation, *, input_chars: int,
                segment_id: str | None = None, prompt_version: str | None = None,
                prompt_hash: str | None = None):
        return self.runtime.invoke(
            agent=type(agent).__name__, prompt_version=prompt_version or agent.PROMPT_VERSION,
            prompt_hash=prompt_hash or agent.PROMPT_HASH,
            operation=operation, input_chars=input_chars, segment_id=segment_id,
        )

    def _transcribe_page(self, page_number: int, image_bytes: bytes, text: str) -> str:
        try:
            transcription = self.runtime.invoke(
                agent=type(self.vision_transcriber).__name__,
                prompt_version=self.vision_transcriber.PROMPT_VERSION,
                prompt_hash=self.vision_transcriber.PROMPT_HASH,
                operation=lambda: self.vision_transcriber.run(page_number, image_bytes, text),
                input_chars=len(text), segment_id=f"page-{page_number}", max_retries=1,
            )
            if self._active_job_dir is not None:
                marker = (self._active_job_dir / f"pages-{EXTRACTOR_OCR_VERSION}"
                          / f"page-{page_number:04d}.review.json")
                marker.unlink(missing_ok=True)
            if self._dead_letters is not None:
                self._dead_letters.resolve_page(page_number)
            return transcription
        except Exception as error:
            if not text.strip() or self._active_job_dir is None:
                raise
            marker_dir = self._active_job_dir / f"pages-{EXTRACTOR_OCR_VERSION}"
            marker_dir.mkdir(parents=True, exist_ok=True)
            marker = marker_dir / f"page-{page_number:04d}.review.json"
            marker.write_text(json.dumps({
                "page": page_number,
                "issue": "Vision verification failed; local OCR fallback requires review.",
                "error_type": type(error).__name__,
                "error": str(error)[:1000],
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            self.runtime.tracer.emit(
                "vision_fallback_used", run_id=self.runtime.run_id,
                segment_id=f"page-{page_number}", error_type=type(error).__name__,
            )
            if self._dead_letters is not None:
                self._dead_letters.upsert_page(page_number, "vision_transcription", error)
            print(f"  WARNING page {page_number}: Vision failed twice; using review-gated local OCR.",
                  flush=True)
            return text.strip()

    def _page_event(self, page_number: int, status: str, details: dict) -> None:
        if self._manifest is not None:
            self._manifest.update_page(page_number, extraction_status=status, **details)

    def _fallback_pages(self, source: Path) -> set[int]:
        marker_dir = self._job_dir(source) / f"pages-{EXTRACTOR_OCR_VERSION}"
        pages: set[int] = set()
        for marker in marker_dir.glob("page-*.review.json"):
            try:
                pages.add(int(marker.name.split("-")[1].split(".")[0]))
            except (IndexError, ValueError):
                continue
        return pages

    def _seed_page_cache(self, job: BookJob, source: Path) -> None:
        """Backfill page transcripts from older checkpoints created before caching."""
        if job.extractor_version != EXTRACTOR_OCR_VERSION:
            return
        cache_dir = self._job_dir(source) / f"pages-{job.extractor_version}"
        cache_dir.mkdir(parents=True, exist_ok=True)
        pages: dict[int, list[str]] = {}
        for segment in job.segments:
            pages.setdefault(segment.page_number, []).append(segment.source_text)
        for page_number, parts in pages.items():
            cache_path = cache_dir / f"page-{page_number:04d}.txt"
            if not cache_path.exists():
                cache_path.write_text("\n\n".join(parts).strip(), encoding="utf-8")

    def _seed_hybrid_cache(
        self, source: Path, old_version: str, new_version: str
    ) -> None:
        """Reuse positioned OCR JSON when only the downstream math policy changes."""
        if not old_version.startswith("hybrid-ocr-math"):
            return
        source_dir = self._job_dir(source) / f"pages-{old_version}"
        destination_dir = self._job_dir(source) / f"pages-{new_version}"
        if not source_dir.exists():
            return
        destination_dir.mkdir(parents=True, exist_ok=True)
        for cache_path in source_dir.glob("page-*.json"):
            target = destination_dir / cache_path.name
            if not target.exists():
                shutil.copy2(cache_path, target)

    def _recognize_formulas(self, job: BookJob, state_path: Path) -> None:
        candidates = [
            asset for asset in job.math_assets
            if asset.recognition_status == "pending"
            or (
                asset.recognition_status == "review"
                and any(
                    error.startswith("formula_recognition_failed:")
                    for error in asset.latex_validation_errors
                )
            )
        ]
        if not candidates:
            return
        by_page: dict[int, list] = {}
        for asset in candidates:
            by_page.setdefault(asset.page_number, []).append(asset)
        render_root = self._active_job_dir / "latex-renders-v1"
        for index, (page_number, assets) in enumerate(sorted(by_page.items()), start=1):
            print(
                f"  FormulaTranscriberAgent page {page_number} "
                f"({index}/{len(by_page)}, {len(assets)} candidate(s))...",
                flush=True,
            )
            try:
                image_bytes, metadata = build_formula_contact_sheet(assets)
                result = self.runtime.invoke(
                    agent=type(self.formula_transcriber).__name__,
                    prompt_version=self.formula_transcriber.PROMPT_VERSION,
                    prompt_hash=self.formula_transcriber.PROMPT_HASH,
                    operation=lambda: self.formula_transcriber.run(
                        page_number, image_bytes, metadata
                    ),
                    input_chars=sum(len(item["ocr_hint"]) for item in metadata),
                    segment_id=f"formula-page-{page_number}",
                    max_retries=1,
                )
            except Exception as error:
                for asset in assets:
                    asset.recognition_status = "review"
                    asset.latex_validation_errors = [
                        f"formula_recognition_failed:{type(error).__name__}"
                    ]
                if self._dead_letters is not None:
                    self._dead_letters.upsert_page(page_number, "formula_transcription", error)
                self._save(job, state_path)
                print(
                    f"  WARNING page {page_number}: formula recognition failed; "
                    "retaining source crops behind review.",
                    flush=True,
                )
                continue

            recognized = {item.asset_id: item for item in result.items}
            recovered_assets: list = []
            for asset in assets:
                item = recognized[asset.id]
                asset.prompt_version = self.formula_transcriber.PROMPT_VERSION
                apply_formula_recognition(asset, item, render_root)
                if (
                    item.kind == "prose"
                    and item.confidence >= 0.90
                    and (item.normalized_source or asset.source_text).strip()
                ):
                    recovered_assets.append((asset, item, False))
                elif (
                    item.kind == "mixed"
                    and item.confidence >= 0.90
                    and item.normalized_source.strip()
                ):
                    mixed_errors = validate_mixed_mathtext(item.normalized_source)
                    if mixed_errors:
                        asset.recognition_status = "review"
                        asset.latex_validation_errors = mixed_errors
                    else:
                        recovered_assets.append((asset, item, True))

            if recovered_assets:
                recovered_ids = {asset.id for asset, _, _ in recovered_assets}
                existing_ids = {segment.id for segment in job.segments}
                for asset, item, contains_inline_latex in recovered_assets:
                    segment_id = asset.id.replace("-m", "-f", 1)
                    if segment_id in existing_ids:
                        continue
                    recovered_text = (
                        item.normalized_source or asset.source_text
                    ).strip()
                    duplicate_ids = {
                        segment.id
                        for segment in job.segments
                        if segment.page_number == asset.page_number
                        and _is_recovered_segment_duplicate(
                            segment, asset.bbox, recovered_text
                        )
                    }
                    if duplicate_ids:
                        job.segments = [
                            segment
                            for segment in job.segments
                            if segment.id not in duplicate_ids
                        ]
                        existing_ids.difference_update(duplicate_ids)
                    job.segments.append(Segment(
                        id=segment_id,
                        page_number=asset.page_number,
                        source_text=recovered_text,
                        bbox=asset.bbox,
                        font_size=_source_pdf_font_size(
                            job.source_path, asset.page_number, asset.bbox
                        ),
                        font_name="Times-Roman",
                        contains_inline_latex=contains_inline_latex,
                        source_asset_path=asset.image_path,
                        source_asset_sha256=asset.sha256,
                        source_issues=[
                            (
                                "Mixed prose and LaTeX reconstructed from source-image evidence."
                                if contains_inline_latex
                                else
                                "Recovered from a formula-detector false positive by vision classification."
                            )
                        ],
                        prompt_versions={
                            "formula_classifier": self.formula_transcriber.PROMPT_VERSION
                        },
                    ))
                    existing_ids.add(segment_id)
                job.math_assets = [
                    asset for asset in job.math_assets if asset.id not in recovered_ids
                ]
                job.segments.sort(key=lambda item: (item.page_number, item.bbox or (0, 0, 0, 0)))
            if self._dead_letters is not None:
                self._dead_letters.resolve_page(page_number)
            self._save(job, state_path)

    def _refresh_deterministic_qa(self, job: BookJob) -> bool:
        """Re-evaluate checkpoint rules when the local QA contract changes."""
        changed = False
        for segment in job.segments:
            if not segment.translated_text or segment.is_math:
                continue
            model_issues = [
                issue for issue in segment.qa_issues
                if issue not in QAAgent.DETERMINISTIC_ISSUE_MESSAGES
            ]
            deterministic = self.qa.deterministic_issues(
                segment.source_text, segment.translated_text
            )
            issues = list(dict.fromkeys(model_issues + deterministic))
            status = "review" if issues else "pass"
            review_status = segment.review_status
            if status == "review" and review_status == "not_required":
                review_status = "pending"
            elif status == "pass" and review_status == "pending":
                review_status = "not_required"
            if (issues != segment.qa_issues or status != segment.qa_status
                    or review_status != segment.review_status):
                segment.qa_issues = issues
                segment.qa_status = status
                segment.review_status = review_status
                changed = True
        return changed

    def _load_or_create(
        self, source: Path, page_limit: int | None
    ) -> tuple[BookJob, Path]:
        state_path = self._job_dir(source) / "state.json"
        total_pages = pdf_page_count(source)
        use_ocr = pdf_requires_ocr(source)
        extractor_version = EXTRACTOR_HYBRID_VERSION if use_ocr else EXTRACTOR_TEXT_VERSION
        if self._manifest is not None:
            self._manifest.ensure_extractor(extractor_version)
        required_pages = total_pages if page_limit is None else min(page_limit, total_pages)

        old_job: BookJob | None = None
        if state_path.exists():
            old_job = BookJob.model_validate_json(state_path.read_text(encoding="utf-8"))
            self._seed_page_cache(old_job, source)
            if (
                old_job.extractor_version == extractor_version
                and old_job.extracted_pages >= required_pages
            ):
                changed = self._refresh_deterministic_qa(old_job)
                if not old_job.extractor_version.startswith("hybrid-ocr"):
                    for segment in old_job.segments:
                        protected = looks_like_math_block(segment.source_text, segment.font_name)
                        if segment.is_math != protected:
                            segment.is_math = protected
                            changed = True
                if changed:
                    self._save(old_job, state_path)
                return old_job, state_path

            if old_job.extractor_version != extractor_version:
                self._seed_hybrid_cache(
                    source, old_job.extractor_version, extractor_version
                )
                if old_job.extractor_version.startswith(("layout-text", "scene-text")) and extractor_version.startswith("scene-text"):
                    print("Rebuilding text frames for the scene renderer; preserving book profile and glossary.")
                    archive = state_path.with_name(f"state.{old_job.extractor_version}.json")
                    if not archive.exists():
                        shutil.copy2(state_path, archive)
                else:
                    print("Archiving checkpoint produced by an incompatible PDF extractor.")
                    archive = state_path.with_name(f"state.{old_job.extractor_version}.json")
                    if not archive.exists():
                        shutil.copy2(state_path, archive)

        math_assets = []
        if use_ocr:
            segments, math_assets, extracted_count = extract_hybrid_document(
                source,
                self._job_dir(source) / f"pages-{extractor_version}",
                self._job_dir(source) / f"math-assets-{extractor_version}",
                page_limit=page_limit,
                timeout_seconds=self.settings.local_ocr_timeout_seconds,
                page_event_callback=self._page_event,
            )
            pages = [None] * extracted_count
        else:
            segments = extract_layout_segments(source, page_limit=page_limit)
            extracted_count = total_pages if page_limit is None else min(page_limit, total_pages)
            pages = [None] * extracted_count
        job = BookJob(
            source_path=str(source.resolve()),
            source_language=self.settings.source_language,
            target_language=self.settings.target_language,
            total_pages=total_pages,
            extracted_pages=len(pages),
            extractor_version=extractor_version,
            segments=segments,
            math_assets=math_assets,
        )
        if old_job is not None:
            if old_job.extractor_version == extractor_version:
                completed = {segment.id: segment for segment in old_job.segments if segment.translated_text}
                for segment in job.segments:
                    if segment.id in completed:
                        saved = completed[segment.id]
                        segment.translated_text = saved.translated_text
                        segment.translation_notes = saved.translation_notes
                        segment.uncertain_terms = saved.uncertain_terms
                        segment.source_issues = list(dict.fromkeys(
                            segment.source_issues + saved.source_issues
                        ))
                        segment.qa_status = saved.qa_status
                        segment.qa_issues = saved.qa_issues
                        segment.review_status = saved.review_status
                        if segment.qa_status == "review" and segment.review_status == "not_required":
                            segment.review_status = "pending"
            elif (old_job.extractor_version.startswith("hybrid-ocr-math")
                  and extractor_version.startswith("hybrid-ocr-math")):
                # A detector/layout contract upgrade can keep translations only
                # when the complete OCR prose block is byte-for-byte unchanged.
                completed_by_source = {
                    (segment.page_number, segment.source_text): segment
                    for segment in old_job.segments
                    if segment.translated_text
                    and segment.review_status not in {"pending", "rejected"}
                }
                for segment in job.segments:
                    saved = completed_by_source.get((segment.page_number, segment.source_text))
                    if saved is None:
                        continue
                    segment.translated_text = saved.translated_text
                    segment.translation_notes = saved.translation_notes
                    segment.uncertain_terms = saved.uncertain_terms
                    segment.qa_status = saved.qa_status
                    segment.qa_issues = saved.qa_issues
                    segment.review_status = saved.review_status
                    segment.prompt_versions = saved.prompt_versions
            job.profile = old_job.profile
            job.glossary = old_job.glossary
        self._save(job, state_path)
        return job, state_path

    def run(
        self,
        source: Path,
        max_segments: int | None = None,
        max_pages: int | None = None,
    ) -> BookJob:
        # max_pages is the page-scope contract. max_segments is only a model-call
        # cost limiter; the legacy fallback keeps old POC commands compatible.
        self._configure_control_plane(source)
        if max_pages is not None:
            if max_pages < 1:
                raise ValueError("max_pages must be at least 1.")
            page_limit = max_pages
        else:
            page_limit = None if max_segments is None else max(3, max_segments)
        job, state_path = self._load_or_create(source, page_limit)
        self._progress("extracted", job.extracted_pages, job.total_pages)
        if job.extractor_version.startswith("hybrid-ocr-math"):
            self._recognize_formulas(job, state_path)
        sample = "\n\n".join(segment.source_text for segment in job.segments)[:24000]

        if job.profile is None:
            self._progress("analyzing", 0, 1)
            print("[1/4] BookAnalyzerAgent: analyzing book...")
            job.profile = self._invoke(
                self.analyzer,
                lambda: self.analyzer.run(sample, job.source_language, job.target_language),
                input_chars=len(sample),
            )
            self._save(job, state_path)
            self._progress("analyzing", 1, 1)

        if not job.glossary:
            self._progress("glossary", 0, 1)
            print("[2/4] GlossaryAgent: building book glossary...")
            job.glossary = self._invoke(
                self.glossary_agent,
                lambda: self.glossary_agent.run(sample, job.profile, job.target_language),
                input_chars=len(sample),
            )
            self._save(job, state_path)
            self._progress("glossary", 1, 1)

        pending = [
            segment for segment in job.segments
            if not segment.translated_text and not segment.is_math
        ]
        if max_segments is not None:
            pending = pending[:max_segments]

        print(f"[3/4] TranslatorAgent + QAAgent: {len(pending)} segment(s)...")
        previous_translation = ""
        completed = [s for s in job.segments if s.translated_text]
        if completed:
            previous_translation = completed[-1].translated_text or ""

        for index, segment in enumerate(pending, start=1):
            self._progress("translating", index - 1, len(pending))
            print(f"  - {index}/{len(pending)} {segment.id}")
            result = self._invoke(
                self.translator,
                lambda: self.translator.run(segment, job.profile, job.glossary,
                                            previous_translation, job.target_language),
                input_chars=len(segment.source_text) + len(previous_translation[-1200:]),
                segment_id=segment.id,
            )
            if result.segment_id != segment.id:
                raise RuntimeError(
                    f"Model returned segment {result.segment_id}, expected {segment.id}."
                )
            segment.translated_text = result.translated_text
            segment.uncertain_terms = result.uncertain_terms
            segment.translation_notes = result.notes
            segment.prompt_versions["translator"] = self.translator.PROMPT_VERSION

            edited = self._invoke(
                self.editor,
                lambda: self.editor.run(segment, segment.translated_text, job.profile,
                                        job.glossary, job.target_language),
                input_chars=len(segment.source_text) + len(segment.translated_text),
                segment_id=segment.id,
            )
            if edited.segment_id != segment.id:
                raise RuntimeError(f"Editor returned segment {edited.segment_id}, expected {segment.id}.")
            segment.translated_text = edited.translated_text
            segment.translation_notes.extend(edited.notes)
            segment.prompt_versions["editor"] = self.editor.PROMPT_VERSION

            qa = self._invoke(
                self.qa,
                lambda: self.qa.run(segment, segment.translated_text, job.glossary,
                                    job.target_language),
                input_chars=len(segment.source_text) + len(segment.translated_text),
                segment_id=segment.id,
            )
            segment.prompt_versions["qa"] = self.qa.PROMPT_VERSION
            if qa.suggested_translation:
                segment.translated_text = qa.suggested_translation
                segment.translation_notes.append(
                    "QA replacement was applied automatically; review the flagged issues."
                )
                remaining_issues = self.qa.deterministic_issues(
                    segment.source_text, segment.translated_text
                )
                segment.qa_status = "review" if remaining_issues else "pass"
                segment.qa_issues = remaining_issues
            else:
                segment.qa_status = qa.status
                segment.qa_issues = qa.issues
            if segment.source_issues:
                segment.qa_status = "review"
                segment.qa_issues = list(dict.fromkeys(
                    segment.qa_issues + segment.source_issues
                ))
            segment.review_status = "pending" if segment.qa_status == "review" else "not_required"
            previous_translation = segment.translated_text
            self._save(job, state_path)
            if self._manifest is not None:
                page_segments = [item for item in job.segments
                                 if item.page_number == segment.page_number]
                self._manifest.update_page(
                    segment.page_number,
                    segments_total=len(page_segments),
                    segments_translated=sum(bool(item.translated_text) for item in page_segments),
                    pending_review=sum(item.review_status == "pending" for item in page_segments),
                )
            self._progress("translating", index, len(pending))

        if job.extractor_version.startswith("hybrid-ocr"):
            layout_segments = [
                item for item in job.segments
                if item.bbox and item.translated_text and not item.contains_inline_latex
            ]
            self._progress("layout_fit", 0, len(layout_segments))
            print("  LayoutFitAgent: checking immutable prose frames...")
            layout_index = 0
            for segment in job.segments:
                if (
                    not segment.bbox
                    or not segment.translated_text
                    or segment.contains_inline_latex
                ):
                    continue
                layout_index += 1
                rect = pymupdf.Rect(*segment.bbox)
                style = _style(segment)
                height = _measured_height(
                    segment.translated_text, style, float(segment.font_size or 10), rect.width
                )
                single_line_fits = (
                    "\n" not in segment.translated_text
                    and _font(style).text_length(
                        segment.translated_text, fontsize=float(segment.font_size or 10)
                    ) <= rect.width
                )
                fit_tolerance = max(0.5, float(segment.font_size or 10) * 0.3)
                if height <= rect.height + fit_tolerance or single_line_fits:
                    fit_issue = "Translation does not fit the immutable layout frame."
                    if fit_issue in segment.qa_issues:
                        segment.qa_issues = [issue for issue in segment.qa_issues if issue != fit_issue]
                        if not segment.qa_issues:
                            segment.qa_status = "pass"
                            segment.review_status = "not_required"
                        self._save(job, state_path)
                    self._progress("layout_fit", layout_index, len(layout_segments))
                    continue
                for fit_attempt in range(2):
                    ratio = min(1.0, rect.height / max(height, 0.1))
                    max_characters = max(4, int(len(segment.translated_text) * ratio * 0.93))
                    max_lines = max(1, int(rect.height / (float(segment.font_size or 10) * 1.18)))
                    fitted = self._invoke(
                        self.editor,
                        lambda: self.editor.fit(
                            segment, segment.translated_text or "", job.target_language,
                            max_lines, max_characters,
                        ),
                        input_chars=len(segment.source_text) + len(segment.translated_text or ""),
                        segment_id=segment.id,
                        prompt_version=self.editor.FIT_PROMPT_VERSION,
                        prompt_hash=self.editor.FIT_PROMPT_HASH,
                    )
                    if fitted.segment_id != segment.id:
                        raise RuntimeError(
                            f"Layout editor returned segment {fitted.segment_id}, expected {segment.id}."
                        )
                    segment.translated_text = fitted.translated_text
                    segment.translation_notes.extend(fitted.notes)
                    segment.prompt_versions["layout_fit"] = self.editor.FIT_PROMPT_VERSION
                    height = _measured_height(
                        segment.translated_text, style,
                        float(segment.font_size or 10), rect.width,
                    )
                    self._save(job, state_path)
                    single_line_fits = (
                        "\n" not in segment.translated_text
                        and _font(style).text_length(
                            segment.translated_text, fontsize=float(segment.font_size or 10)
                        ) <= rect.width
                    )
                    if height <= rect.height + fit_tolerance or single_line_fits:
                        break
                if height > rect.height + fit_tolerance and not single_line_fits:
                    issue = "Translation does not fit the immutable layout frame."
                    segment.qa_status = "review"
                    segment.qa_issues = list(dict.fromkeys(segment.qa_issues + [issue]))
                    segment.review_status = "pending"
                else:
                    qa = self._invoke(
                        self.qa,
                        lambda: self.qa.run(
                            segment, segment.translated_text or "", job.glossary,
                            job.target_language,
                        ),
                        input_chars=len(segment.source_text) + len(segment.translated_text or ""),
                        segment_id=segment.id,
                    )
                    segment.qa_status = qa.status
                    segment.qa_issues = qa.issues
                    segment.review_status = "pending" if qa.status == "review" else "not_required"
                self._save(job, state_path)
                self._progress("layout_fit", layout_index, len(layout_segments))

        self._progress("rendering", 0, 1)
        print("[4/4] Renderer: writing bilingual output...")
        output_dir = self.root / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        markdown_path = render_markdown(job, output_dir / f"{source.stem}.bilingual.md")
        docx_path = render_docx(job, output_dir / f"{source.stem}.bilingual.docx")
        if any(segment.bbox for segment in job.segments):
            pdf_path, render_report = reconstruct_pdf(
                job,
                output_dir / f"{source.stem}.bilingual.pdf",
                output_dir / f"{source.stem}.render-report.json",
            )
            print(f"  Render QA: {render_report['violation_count']} violation(s); "
                  f"final_ready={render_report['final_ready']}")
        else:
            pdf_path = render_bilingual_pdf(job, output_dir / f"{source.stem}.bilingual.pdf")
            render_report = None
        release_report = build_release_report(
            job, output_dir / f"{source.stem}.release-report.json",
            outputs={"markdown": str(markdown_path), "docx": str(docx_path), "pdf": str(pdf_path)},
            render_report=render_report,
        )
        print(f"  Release gate: {release_report['violation_count']} violation(s); "
              f"final_ready={release_report['final_ready']}")
        print(f"  Markdown: {markdown_path}")
        print(f"  DOCX: {docx_path}")
        print(f"  Layout PDF: {pdf_path}")
        summary = self.runtime.summary()
        summary.update({
            "segments_total": len(job.segments),
            "segments_translated": sum(bool(s.translated_text) for s in job.segments),
            "segments_pending_review": sum(s.review_status == "pending" for s in job.segments),
        })
        if hasattr(self.llm, "usage_summary"):
            usage = self.llm.usage_summary()
            summary["provider_usage"] = usage
            if self.settings.input_cost_per_million_usd or self.settings.output_cost_per_million_usd:
                summary["estimated_cost_usd"] = round(
                    (int(usage.get("prompt_tokens", 0)) / 1_000_000)
                    * self.settings.input_cost_per_million_usd
                    + (int(usage.get("candidate_tokens", 0)) / 1_000_000)
                    * self.settings.output_cost_per_million_usd,
                    6,
                )
        summary_path = self._job_dir(source) / f"run-{self.runtime.run_id}.summary.json"
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        self.runtime.tracer.emit("run_completed", **summary)
        if self._manifest is not None:
            self._manifest.sync_workspace(self._active_job_dir, job)
        print(f"  Harness summary: {summary_path}")
        self._progress("completed", 1, 1)
        return job

    def retry_ocr_page(self, source: Path, page_number: int) -> dict[str, object]:
        """Re-run positioned OCR for one page and replace only that page's work items."""
        source = source.resolve()
        total_pages = pdf_page_count(source)
        if not 1 <= page_number <= total_pages:
            raise ValueError(f"Page must be between 1 and {total_pages}.")
        if not pdf_requires_ocr(source):
            raise ValueError("retry-page is only valid for documents routed through OCR.")
        self._configure_control_plane(source)
        cache_dir = self._active_job_dir / f"pages-{EXTRACTOR_HYBRID_VERSION}"
        asset_root = self._active_job_dir / f"math-assets-{EXTRACTOR_HYBRID_VERSION}"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / f"page-{page_number:04d}.json"
        cache_path.unlink(missing_ok=True)
        page_asset_dir = asset_root / f"page-{page_number:04d}"
        if page_asset_dir.exists():
            shutil.rmtree(page_asset_dir)
        if self._dead_letters is not None:
            self._dead_letters.mark_retrying(page_number)

        page_segments, page_assets = extract_hybrid_page(
            source, page_number, cache_dir, asset_root,
            timeout_seconds=self.settings.local_ocr_timeout_seconds,
        )
        state_path = self._active_job_dir / "state.json"
        job: BookJob | None = None
        if state_path.exists():
            job = BookJob.model_validate_json(state_path.read_text(encoding="utf-8"))
            if job.extractor_version != EXTRACTOR_HYBRID_VERSION:
                raise ValueError("Checkpoint must be rebuilt with the hybrid OCR extractor first.")
            job.segments = sorted(
                [item for item in job.segments if item.page_number != page_number] + page_segments,
                key=lambda item: (item.page_number, item.bbox[1] if item.bbox else 0, item.id),
            )
            job.math_assets = sorted(
                [item for item in job.math_assets if item.page_number != page_number] + page_assets,
                key=lambda item: (item.page_number, item.bbox[1], item.id),
            )
            self._save(job, state_path)
            self._recognize_formulas(job, state_path)
        self._page_event(page_number, "local_ocr_ready", {
            "transcription_source": "local_ocr",
            "segments_total": len(page_segments),
            "segments_translated": 0,
            "pending_review": sum(item.review_status == "pending" for item in page_segments),
        })
        if self._manifest is not None:
            self._manifest.sync_workspace(self._active_job_dir, job)
        return {
            "page": page_number,
            "cached": cache_path.exists(),
            "positioned_ocr": cache_path.exists(),
            "segments": len(page_segments),
            "math_assets": len(page_assets),
            "next_step": (
                "Formula candidates were reclassified; run translate again to translate "
                "the replaced prose and mixed-LaTeX segments."
            ),
        }


def inspect_document(source: Path, max_chars: int) -> dict[str, object]:
    use_ocr = pdf_requires_ocr(source)
    total_pages = pdf_page_count(source)
    # Inspection stays quick: OCR one representative page instead of the whole book.
    pages = extract_pdf(source, page_limit=1 if use_ocr else None, force_ocr=use_ocr)
    segments = segment_pages(pages, max_chars)
    return {
        "file": str(source.resolve()),
        "pages": total_pages,
        "inspection_pages": len(pages),
        "ocr_required": use_ocr,
        "pages_with_text": sum(bool(page.text) for page in pages),
        "characters": sum(len(page.text) for page in pages),
        "segments": len(segments),
        "first_segment_preview": segments[0].source_text[:300] if segments else "",
    }
