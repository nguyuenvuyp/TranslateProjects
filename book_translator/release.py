from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .formula import inline_latex_spans
from .models import BookJob


def build_release_report(
    job: BookJob,
    destination: Path,
    *,
    outputs: dict[str, str],
    render_report: dict | None = None,
) -> dict[str, object]:
    """Apply one publishability contract to layout and OCR documents."""
    violations: list[dict[str, object]] = []
    if job.extracted_pages < job.total_pages:
        violations.append({
            "type": "incomplete_extraction",
            "extracted_pages": job.extracted_pages,
            "total_pages": job.total_pages,
        })
    for segment in job.segments:
        if not segment.is_math and not segment.translated_text:
            violations.append({"type": "untranslated", "segment_id": segment.id,
                               "page": segment.page_number})
        if segment.review_status == "pending":
            violations.append({"type": "pending_review", "segment_id": segment.id,
                               "page": segment.page_number})
        elif segment.review_status == "rejected":
            violations.append({"type": "rejected", "segment_id": segment.id,
                               "page": segment.page_number})
        if segment.contains_inline_latex:
            evidence_path = Path(segment.source_asset_path or "")
            if (
                not segment.source_asset_path
                or not segment.source_asset_sha256
                or not evidence_path.exists()
                or hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                != segment.source_asset_sha256
            ):
                violations.append({
                    "type": "mixed_source_asset_invalid",
                    "segment_id": segment.id,
                    "page": segment.page_number,
                })
            if inline_latex_spans(segment.source_text) != inline_latex_spans(
                segment.translated_text or ""
            ):
                violations.append({
                    "type": "inline_latex_changed",
                    "segment_id": segment.id,
                    "page": segment.page_number,
                })
    math_pages: dict[int, int] = {}
    latex_verified = 0
    source_fallback = 0
    latex_review = 0
    for asset in job.math_assets:
        math_pages[asset.page_number] = math_pages.get(asset.page_number, 0) + 1
        path = Path(asset.image_path)
        if not path.exists():
            violations.append({"type": "math_asset_missing", "asset_id": asset.id,
                               "page": asset.page_number})
        elif hashlib.sha256(path.read_bytes()).hexdigest() != asset.sha256:
            violations.append({"type": "math_asset_hash_mismatch", "asset_id": asset.id,
                               "page": asset.page_number})
        if asset.recognition_status == "verified_latex":
            latex_verified += 1
            render_path = Path(asset.latex_render_path or "")
            if not asset.latex_render_path or not render_path.exists():
                violations.append({
                    "type": "latex_render_missing",
                    "asset_id": asset.id,
                    "page": asset.page_number,
                })
            elif (
                not asset.latex_render_sha256
                or hashlib.sha256(render_path.read_bytes()).hexdigest()
                != asset.latex_render_sha256
            ):
                violations.append({
                    "type": "latex_render_hash_mismatch",
                    "asset_id": asset.id,
                    "page": asset.page_number,
                })
        elif asset.recognition_status == "review":
            latex_review += 1
            violations.append({
                "type": "math_recognition_review",
                "asset_id": asset.id,
                "page": asset.page_number,
                "errors": asset.latex_validation_errors,
            })
        else:
            source_fallback += 1

    if render_report is not None:
        content_types = {"untranslated", "pending_review", "rejected"}
        for item in render_report.get("violations", []):
            if item.get("type") in content_types:
                continue
            violations.append({
                **item,
                "type": f"render_{item.get('type', 'violation')}",
            })

    report: dict[str, object] = {
        "source": job.source_path,
        "extractor_version": job.extractor_version,
        "pages": {"total": job.total_pages, "extracted": job.extracted_pages},
        "segments": {
            "total": len(job.segments),
            "translated": sum(bool(item.translated_text) for item in job.segments),
            "pending_review": sum(item.review_status == "pending" for item in job.segments),
            "approved": sum(item.review_status == "approved" for item in job.segments),
            "rejected": sum(item.review_status == "rejected" for item in job.segments),
        },
        "math_assets": {
            "total": len(job.math_assets),
            "pages": len(math_pages),
            "policy": "verified_latex_else_source_evidence",
            "latex_verified": latex_verified,
            "source_fallback": source_fallback,
            "review": latex_review,
        },
        "outputs": outputs,
        "violations": violations,
        "violation_count": len(violations),
        "final_ready": not violations,
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix(destination.suffix + ".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(destination)
    return report
