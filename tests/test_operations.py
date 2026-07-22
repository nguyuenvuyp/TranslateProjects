from pathlib import Path

from book_translator.models import BookJob, Segment
import pytest

from book_translator.operations import DeadLetterStore, DocumentRunLock, PageManifestStore
from book_translator.release import build_release_report


def _job(source: Path, *, extracted_pages: int = 2, pending: bool = False) -> BookJob:
    return BookJob(
        source_path=str(source), source_language="English", target_language="Vietnamese",
        total_pages=2, extracted_pages=extracted_pages, extractor_version="layout-ocr-v1",
        segments=[Segment(
            id="p0001-s00001", page_number=1, source_text="source",
            translated_text="translation", qa_status="review" if pending else "pass",
            review_status="pending" if pending else "not_required",
        )],
    )


def test_manifest_reconciles_verified_and_fallback_page_caches(tmp_path: Path):
    source = tmp_path / "book.pdf"
    source.write_bytes(b"pdf")
    job_dir = tmp_path / ".work" / "book"
    cache = job_dir / "pages-layout-ocr-v1"
    cache.mkdir(parents=True)
    (cache / "page-0001.txt").write_text("verified", encoding="utf-8")
    (cache / "page-0002.txt").write_text("fallback", encoding="utf-8")
    (cache / "page-0002.review.json").write_text('{"page": 2}', encoding="utf-8")
    store = PageManifestStore(job_dir / "page-manifest.json", source, 2)

    manifest = store.sync_workspace(job_dir, _job(source))
    summary = store.summary(manifest)

    assert summary["pages_extracted"] == 2
    assert summary["vision_verified"] == 1
    assert summary["ocr_fallback"] == 1
    assert manifest.pages["1"].segments_translated == 1


def test_manifest_resets_page_truth_when_extractor_contract_changes(tmp_path: Path):
    source = tmp_path / "book.pdf"
    source.write_bytes(b"pdf")
    store = PageManifestStore(tmp_path / "page-manifest.json", source, 2)
    store.ensure_extractor("layout-ocr-v1")
    store.update_page(1, extraction_status="vision_verified", transcription_source="vision")

    manifest = store.ensure_extractor("hybrid-ocr-math-image-v1")

    assert manifest.extractor_version == "hybrid-ocr-math-image-v1"
    assert manifest.pages == {}


def test_dead_letter_is_idempotently_updated_and_resolved(tmp_path: Path):
    store = DeadLetterStore(tmp_path / "dead-letters.json")
    store.upsert_page(29, "vision_transcription", TimeoutError("first"))
    store.upsert_page(29, "vision_transcription", TimeoutError("second"))

    assert len(store.pending()) == 1
    assert store.pending()[0].failures == 2
    store.resolve_page(29)
    assert store.pending() == []


def test_release_gate_blocks_incomplete_or_pending_work(tmp_path: Path):
    source = tmp_path / "book.pdf"
    report = build_release_report(
        _job(source, extracted_pages=1, pending=True),
        tmp_path / "release.json", outputs={"pdf": "out.pdf"},
    )

    assert report["final_ready"] is False
    types = {item["type"] for item in report["violations"]}
    assert types == {"incomplete_extraction", "pending_review"}


def test_document_lock_rejects_a_second_writer(tmp_path: Path):
    lock_path = tmp_path / "run.lock"
    with DocumentRunLock(lock_path):
        with pytest.raises(RuntimeError, match="already running"):
            with DocumentRunLock(lock_path):
                pass
