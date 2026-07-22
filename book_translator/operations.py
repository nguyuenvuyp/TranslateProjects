from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .models import BookJob


class DocumentRunLock:
    """Process-held file lock preventing concurrent mutation of one document job."""
    def __init__(self, path: Path):
        self.path = path
        self._stream = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists() or self.path.stat().st_size == 0:
            self.path.write_bytes(b"0")
        self._stream = self.path.open("r+b", buffering=0)
        try:
            if os.name == "nt":
                import msvcrt
                self._stream.seek(0)
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self._stream.close()
            self._stream = None
            raise RuntimeError(
                "Another translation process is already running for this document."
            ) from error
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._stream is None:
            return
        try:
            self._stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
        finally:
            self._stream.close()
            self._stream = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


PageExtractionStatus = Literal[
    "pending", "ocr_started", "local_ocr_ready", "vision_verified",
    "ocr_fallback", "text_extracted", "failed",
]


class PageRecord(BaseModel):
    page_number: int
    extraction_status: PageExtractionStatus = "pending"
    transcription_source: Literal["none", "pdf_text", "vision", "local_ocr"] = "none"
    segments_total: int = 0
    segments_translated: int = 0
    pending_review: int = 0
    last_error: str | None = None
    updated_at: str = Field(default_factory=_now)


class PageManifest(BaseModel):
    source: str
    total_pages: int
    extractor_version: str | None = None
    pages: dict[str, PageRecord] = Field(default_factory=dict)
    updated_at: str = Field(default_factory=_now)


class PageManifestStore:
    def __init__(self, path: Path, source: Path, total_pages: int):
        self.path = path
        self.source = str(source.resolve())
        self.total_pages = total_pages

    def load(self) -> PageManifest:
        if self.path.exists():
            manifest = PageManifest.model_validate_json(self.path.read_text(encoding="utf-8"))
            manifest.total_pages = self.total_pages
            return manifest
        return PageManifest(source=self.source, total_pages=self.total_pages)

    def save(self, manifest: PageManifest) -> None:
        manifest.updated_at = _now()
        _write_json_atomic(self.path, manifest.model_dump(mode="json"))

    def update_page(self, page_number: int, **changes) -> PageRecord:
        manifest = self.load()
        key = str(page_number)
        record = manifest.pages.get(key, PageRecord(page_number=page_number))
        for name, value in changes.items():
            setattr(record, name, value)
        record.updated_at = _now()
        manifest.pages[key] = record
        self.save(manifest)
        return record

    def ensure_extractor(self, extractor_version: str) -> PageManifest:
        """Reset stale per-page truth when the extraction contract changes."""
        manifest = self.load()
        if manifest.extractor_version != extractor_version:
            manifest.extractor_version = extractor_version
            manifest.pages = {}
            self.save(manifest)
        return manifest

    def sync_workspace(
        self, job_dir: Path, job: BookJob | None = None, *, persist: bool = True
    ) -> PageManifest:
        """Reconcile the manifest from durable caches and checkpoint truth."""
        if job is not None:
            manifest = self.ensure_extractor(job.extractor_version)
        else:
            manifest = self.load()
        cache_dir = job_dir / f"pages-{job.extractor_version}" if job is not None else job_dir / "pages-layout-ocr-v1"
        for page_number in range(1, self.total_pages + 1):
            key = str(page_number)
            record = manifest.pages.get(key, PageRecord(page_number=page_number))
            cache = cache_dir / f"page-{page_number:04d}.json"
            if not cache.exists():
                cache = cache_dir / f"page-{page_number:04d}.txt"
            marker = cache_dir / f"page-{page_number:04d}.review.json"
            if cache.exists():
                if marker.exists():
                    record.extraction_status = "ocr_fallback"
                    record.transcription_source = "local_ocr"
                elif job is not None and job.extractor_version.startswith("hybrid-ocr"):
                    record.extraction_status = "local_ocr_ready"
                    record.transcription_source = "local_ocr"
                else:
                    record.extraction_status = "vision_verified"
                    record.transcription_source = "vision"
            elif job is not None and job.extractor_version.startswith("scene-text") \
                    and page_number <= job.extracted_pages:
                record.extraction_status = "text_extracted"
                record.transcription_source = "pdf_text"
            manifest.pages[key] = record

        if job is not None:
            grouped: dict[int, list] = {}
            for segment in job.segments:
                grouped.setdefault(segment.page_number, []).append(segment)
            for page_number, segments in grouped.items():
                record = manifest.pages[str(page_number)]
                record.segments_total = len(segments)
                record.segments_translated = sum(bool(item.translated_text) for item in segments)
                record.pending_review = sum(item.review_status == "pending" for item in segments)
                record.updated_at = _now()
        if persist:
            self.save(manifest)
        return manifest

    @staticmethod
    def summary(manifest: PageManifest) -> dict[str, object]:
        records = list(manifest.pages.values())
        counts = {
            status: sum(item.extraction_status == status for item in records)
            for status in (
                "pending", "ocr_started", "local_ocr_ready", "vision_verified",
                "ocr_fallback", "text_extracted", "failed",
            )
        }
        completed = sum(item.extraction_status in {
            "local_ocr_ready", "vision_verified", "ocr_fallback", "text_extracted"
        } for item in records)
        return {
            "total_pages": manifest.total_pages,
            "pages_extracted": completed,
            "pages_pending": manifest.total_pages - completed,
            "vision_verified": counts["vision_verified"],
            "positioned_ocr": counts["local_ocr_ready"],
            "ocr_fallback": counts["ocr_fallback"],
            "text_extracted": counts["text_extracted"],
            "failed": counts["failed"],
            "segments_total": sum(item.segments_total for item in records),
            "segments_translated": sum(item.segments_translated for item in records),
            "pending_review": sum(item.pending_review for item in records),
        }


class DeadLetterItem(BaseModel):
    key: str
    stage: str
    page_number: int | None = None
    segment_id: str | None = None
    status: Literal["pending", "retrying", "resolved"] = "pending"
    failures: int = 1
    error_type: str
    error: str
    first_seen: str = Field(default_factory=_now)
    last_seen: str = Field(default_factory=_now)
    resolved_at: str | None = None


class DeadLetterStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, DeadLetterItem]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return {key: DeadLetterItem.model_validate(value) for key, value in raw.items()}

    def save(self, items: dict[str, DeadLetterItem]) -> None:
        _write_json_atomic(
            self.path, {key: value.model_dump(mode="json") for key, value in items.items()}
        )

    def upsert_page(self, page_number: int, stage: str, error: Exception) -> DeadLetterItem:
        items = self.load()
        key = f"{stage}:page-{page_number}"
        if key in items:
            item = items[key]
            item.failures += 1
            item.status = "pending"
            item.error_type = type(error).__name__
            item.error = str(error)[:2000]
            item.last_seen = _now()
            item.resolved_at = None
        else:
            item = DeadLetterItem(
                key=key, stage=stage, page_number=page_number,
                error_type=type(error).__name__, error=str(error)[:2000],
            )
        items[key] = item
        self.save(items)
        return item

    def resolve_page(self, page_number: int, stage: str = "vision_transcription") -> None:
        items = self.load()
        key = f"{stage}:page-{page_number}"
        if key not in items:
            return
        items[key].status = "resolved"
        items[key].resolved_at = _now()
        items[key].last_seen = _now()
        self.save(items)

    def mark_retrying(self, page_number: int, stage: str = "vision_transcription") -> None:
        items = self.load()
        key = f"{stage}:page-{page_number}"
        if key not in items:
            return
        items[key].status = "retrying"
        items[key].last_seen = _now()
        self.save(items)

    def pending(self) -> list[DeadLetterItem]:
        return [item for item in self.load().values() if item.status != "resolved"]

    def backfill_markers(self, cache_dir: Path) -> None:
        items = self.load()
        changed = False
        for marker in cache_dir.glob("page-*.review.json"):
            try:
                payload = json.loads(marker.read_text(encoding="utf-8"))
                page_number = int(payload.get("page"))
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            key = f"vision_transcription:page-{page_number}"
            if key in items:
                continue
            items[key] = DeadLetterItem(
                key=key, stage="vision_transcription", page_number=page_number,
                error_type=str(payload.get("error_type", "VisionFallback")),
                error=str(payload.get("error", payload.get("issue", "Review required")))[:2000],
            )
            changed = True
        if changed:
            self.save(items)

    def snapshot_with_markers(self, cache_dir: Path) -> list[DeadLetterItem]:
        """Read-only reconciliation for status commands during an active run."""
        items = self.load()
        for marker in cache_dir.glob("page-*.review.json"):
            try:
                payload = json.loads(marker.read_text(encoding="utf-8"))
                page_number = int(payload.get("page"))
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
            key = f"vision_transcription:page-{page_number}"
            if key not in items:
                items[key] = DeadLetterItem(
                    key=key, stage="vision_transcription", page_number=page_number,
                    error_type=str(payload.get("error_type", "VisionFallback")),
                    error=str(payload.get("error", payload.get("issue", "Review required")))[:2000],
                )
        return list(items.values())
