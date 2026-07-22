from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
import pymupdf

from .formula import (
    inline_latex_spans,
    render_mixed_mathtext_bytes,
    validate_mixed_mathtext,
)
from .models import BookJob, MathAsset, Segment
from .fonts import font_files


FONT_FILES = font_files()


@dataclass
class PlacedBlock:
    segment: Segment
    source_rect: pymupdf.Rect
    target_rect: pymupdf.Rect
    lines: list[str]


def _style(segment: Segment) -> str:
    if segment.is_bold and segment.is_italic:
        return "bold_italic"
    if segment.is_bold:
        return "bold"
    if segment.is_italic:
        return "italic"
    return "regular"


def _font(style: str) -> pymupdf.Font:
    path = FONT_FILES[style]
    if not path.exists():
        path = FONT_FILES["regular"]
    return pymupdf.Font(fontfile=str(path))


def _wrap(text: str, font: pymupdf.Font, size: float, width: float) -> list[str]:
    lines: list[str] = []
    for paragraph in text.replace("\r", "").split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        current = ""
        for word in paragraph.split():
            candidate = word if not current else f"{current} {word}"
            if font.text_length(candidate, fontsize=size) <= width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
    return lines


@lru_cache(maxsize=2048)
def _measured_height(text: str, style: str, size: float, width: float) -> float:
    """Measure with the same PDF textbox engine used by the final renderer."""
    width = max(4.0, round(float(width), 3))
    document = pymupdf.open()
    page = document.new_page(width=width, height=2000)
    fontfile = FONT_FILES[style] if FONT_FILES[style].exists() else FONT_FILES["regular"]
    page.insert_font(fontname="BT_measure", fontfile=str(fontfile))
    spare = page.insert_textbox(
        pymupdf.Rect(0, 0, width, 2000),
        text,
        fontname="BT_measure",
        fontfile=str(fontfile),
        fontsize=size,
        lineheight=1.18,
    )
    document.close()
    if spare < 0:
        return 2000 + abs(float(spare))
    return 2000 - float(spare) + 0.25


def _horizontal_overlap(a: pymupdf.Rect, b: pymupdf.Rect) -> float:
    overlap = max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0))
    return overlap / max(1.0, min(a.width, b.width))


def _layout_page(
    segments: list[Segment], page_rect: pymupdf.Rect, *, reflow: bool = True
) -> tuple[list[PlacedBlock], list[dict]]:
    placed: list[PlacedBlock] = []
    violations: list[dict] = []
    # The source PDF itself is the page-boundary contract. A fixed artificial
    # margin incorrectly rejects legitimate footer text near the trim edge.
    margin = 0.0
    for segment in sorted((s for s in segments if s.bbox and s.translated_text
                           and not s.is_math and not s.contains_inline_latex),
                          key=lambda s: (s.bbox[1], s.bbox[0])):
        source = pymupdf.Rect(*segment.bbox)
        size = float(segment.font_size or 10.0)
        style = _style(segment)
        font = _font(style)
        lines = _wrap(segment.translated_text or "", font, size, max(4.0, source.width))
        required_height = max(
            source.height,
            _measured_height(segment.translated_text or "", style, size, source.width),
        )
        target = pymupdf.Rect(source.x0, source.y0, source.x1, source.y0 + required_height)

        # Reflow only against blocks sharing the same horizontal lane / column.
        if reflow:
            changed = True
            while changed:
                changed = False
                for previous in placed:
                    if _horizontal_overlap(target, previous.target_rect) >= 0.25 and target.y0 < previous.target_rect.y1 + 2:
                        shift = previous.target_rect.y1 + 2 - target.y0
                        target += (0, shift, 0, shift)
                        changed = True

        if target.y1 > page_rect.y1 - margin:
            violations.append({"type": "page_overflow", "segment_id": segment.id,
                               "overflow_points": round(target.y1 - (page_rect.y1 - margin), 2)})
        placed.append(PlacedBlock(segment, source, target, lines))
    return placed, violations


def _render_page_text(page: pymupdf.Page, placed: list[PlacedBlock], violations: list[dict]) -> None:
    registered: set[str] = set()
    for item in placed:
        segment = item.segment
        style = _style(segment)
        fontname = f"BT_{style}"
        fontfile = FONT_FILES[style] if FONT_FILES[style].exists() else FONT_FILES["regular"]
        if fontname not in registered:
            page.insert_font(fontname=fontname, fontfile=str(fontfile))
            registered.add(fontname)
        color = tuple(max(0.0, min(1.0, float(value))) for value in segment.text_color)
        result = page.insert_textbox(
            item.target_rect,
            segment.translated_text or "",
            fontname=fontname,
            fontfile=str(fontfile),
            fontsize=float(segment.font_size or 10.0),
            lineheight=1.18,
            color=color,
            align=pymupdf.TEXT_ALIGN_LEFT,
            overlay=True,
        )
        if result < 0:
            violations.append({"type": "text_not_fitted", "segment_id": segment.id,
                               "deficit_points": round(abs(float(result)), 2)})
        if segment.is_underlined:
            size = float(segment.font_size or 10.0)
            for index, line in enumerate(item.lines):
                line_width = min(item.target_rect.width, _font(style).text_length(line, fontsize=size))
                y = item.target_rect.y0 + size * 1.02 + index * size * 1.18
                page.draw_line((item.target_rect.x0, y), (item.target_rect.x0 + line_width, y),
                               color=color, width=max(0.5, size / 16), overlay=True)


def _render_inline_math_segments(
    page: pymupdf.Page,
    segments: list[Segment],
    violations: list[dict],
    protected_rects: list[pymupdf.Rect] | None = None,
) -> tuple[list[dict], list[pymupdf.Rect]]:
    protected_rects = protected_rects or []
    records: list[dict] = []
    target_rects: list[pymupdf.Rect] = []
    for segment in segments:
        if (
            not segment.contains_inline_latex
            or not segment.bbox
            or not segment.translated_text
        ):
            continue
        source_rect = pymupdf.Rect(*segment.bbox)
        evidence_path = Path(segment.source_asset_path or "")
        evidence_valid = bool(
            segment.source_asset_path
            and segment.source_asset_sha256
            and evidence_path.exists()
            and hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            == segment.source_asset_sha256
        )
        errors = validate_mixed_mathtext(segment.translated_text)
        if inline_latex_spans(segment.source_text) != inline_latex_spans(
            segment.translated_text
        ):
            errors.append("inline_latex_changed")
        mode = "mixed_latex"
        target_rect = pymupdf.Rect(source_rect)
        if errors:
            violations.append({
                "type": "mixed_latex_invalid",
                "segment_id": segment.id,
                "errors": list(dict.fromkeys(errors)),
            })
            if not evidence_valid:
                violations.append({
                    "type": "mixed_source_asset_invalid",
                    "segment_id": segment.id,
                })
                records.append({
                    "segment_id": segment.id,
                    "render_mode": "missing",
                    "errors": errors,
                })
                continue
            page.insert_image(source_rect, filename=str(evidence_path), overlay=True)
            mode = "mixed_source_fallback"
        else:
            color = "#" + "".join(
                f"{round(max(0.0, min(1.0, float(value))) * 255):02x}"
                for value in segment.text_color
            )
            try:
                render_args = {
                    "font_size": float(segment.font_size or 10.0),
                    "bold": segment.is_bold,
                    "italic": segment.is_italic,
                    "color": color,
                }
                full_render = render_mixed_mathtext_bytes(
                    segment.translated_text, **render_args
                )
                if full_render[1][0] <= source_rect.width + 0.5:
                    data, (width, height) = full_render
                    rendered_lines = [(data, width, height)]
                else:
                    tokens = re.findall(
                        r"\$[^$\n]+\$|[^\s]+", segment.translated_text
                    )
                    rendered_lines = []
                    current = ""
                    current_render: tuple[bytes, tuple[float, float]] | None = None
                    for token in tokens:
                        candidate = token if not current else f"{current} {token}"
                        candidate_render = render_mixed_mathtext_bytes(
                            candidate, **render_args
                        )
                        if (
                            current
                            and candidate_render[1][0] > source_rect.width + 0.5
                        ):
                            assert current_render is not None
                            data, (width, height) = current_render
                            rendered_lines.append((data, width, height))
                            current = token
                            current_render = render_mixed_mathtext_bytes(
                                token, **render_args
                            )
                        else:
                            current = candidate
                            current_render = candidate_render
                    if current_render is not None:
                        data, (width, height) = current_render
                        rendered_lines.append((data, width, height))

                line_gap = max(1.0, float(segment.font_size or 10.0) * 0.18)
                content_height = sum(item[2] for item in rendered_lines)
                content_height += line_gap * max(0, len(rendered_lines) - 1)
                available_bottom = page.rect.y1
                obstacle_rects = [
                    pymupdf.Rect(*item.bbox)
                    for item in segments
                    if item is not segment and item.bbox
                ] + protected_rects
                for obstacle in obstacle_rects:
                    if (
                        obstacle.y0 >= source_rect.y1 - 0.5
                        and _horizontal_overlap(source_rect, obstacle) >= 0.25
                    ):
                        available_bottom = min(available_bottom, obstacle.y0 - 1.0)
                available_height = available_bottom - source_rect.y0

                width_overflow = any(
                    width > source_rect.width + 0.5
                    for _, width, _ in rendered_lines
                )
                height_overflow = content_height > available_height + 0.5
                page_overflow = (
                    source_rect.x0
                    + max((width for _, width, _ in rendered_lines), default=0.0)
                    > page.rect.x1
                )
                if width_overflow:
                    violations.append({
                        "type": "mixed_math_width_overflow",
                        "segment_id": segment.id,
                        "overflow_points": round(
                            max(width for _, width, _ in rendered_lines)
                            - source_rect.width,
                            2,
                        ),
                    })
                if height_overflow:
                    violations.append({
                        "type": "mixed_math_height_overflow",
                        "segment_id": segment.id,
                        "overflow_points": round(content_height - available_height, 2),
                    })
                if page_overflow:
                    violations.append({
                        "type": "mixed_math_page_overflow",
                        "segment_id": segment.id,
                        "overflow_points": round(
                            source_rect.x0
                            + max(width for _, width, _ in rendered_lines)
                            - page.rect.x1,
                            2,
                        ),
                    })
                if width_overflow or height_overflow or page_overflow:
                    # Never place a known-overflowing vector. Source evidence is
                    # preferable to corrupting nearby text, formulae, or diagrams.
                    if evidence_valid:
                        page.insert_image(
                            source_rect, filename=str(evidence_path), overlay=True
                        )
                        target_rect = pymupdf.Rect(source_rect)
                        mode = "mixed_source_fallback_overflow"
                    else:
                        violations.append({
                            "type": "mixed_source_asset_invalid",
                            "segment_id": segment.id,
                        })
                        mode = "missing"
                else:
                    y = source_rect.y0 + max(
                        0.0, (source_rect.height - content_height) * 0.5
                    )
                    line_rects: list[pymupdf.Rect] = []
                    for vector_bytes, width, height in rendered_lines:
                        line_rect = pymupdf.Rect(
                            source_rect.x0, y, source_rect.x0 + width, y + height
                        )
                        vector_document = pymupdf.open(
                            stream=vector_bytes, filetype="pdf"
                        )
                        try:
                            page.show_pdf_page(
                                line_rect,
                                vector_document,
                                0,
                                overlay=True,
                                keep_proportion=True,
                            )
                        finally:
                            vector_document.close()
                        line_rects.append(line_rect)
                        y += height + line_gap
                    if line_rects:
                        target_rect = pymupdf.Rect(line_rects[0])
                        for line_rect in line_rects[1:]:
                            target_rect |= line_rect
                    mode = (
                        "mixed_latex_wrapped"
                        if len(rendered_lines) > 1
                        else "mixed_latex"
                    )
            except Exception as error:
                violations.append({
                    "type": "mixed_latex_render_failed",
                    "segment_id": segment.id,
                    "error_type": type(error).__name__,
                })
                if evidence_valid:
                    page.insert_image(source_rect, filename=str(evidence_path), overlay=True)
                    target_rect = source_rect
                    mode = "mixed_source_fallback"
                else:
                    mode = "missing"
        records.append({
            "segment_id": segment.id,
            "render_mode": mode,
            "source_bbox": tuple(round(value, 3) for value in source_rect),
            "target_bbox": tuple(round(value, 3) for value in target_rect),
        })
        target_rects.append(target_rect)
    return records, target_rects


def _background_similarity(source: pymupdf.Page, candidate: pymupdf.Page,
                           masks: list[pymupdf.Rect]) -> dict[str, float]:
    matrix = pymupdf.Matrix(1, 1)
    before = np.frombuffer(source.get_pixmap(matrix=matrix, alpha=False).samples, dtype=np.uint8)
    after_pixmap = candidate.get_pixmap(matrix=matrix, alpha=False)
    after = np.frombuffer(after_pixmap.samples, dtype=np.uint8)
    height, width = after_pixmap.height, after_pixmap.width
    before = before.reshape(height, width, 3)
    after = after.reshape(height, width, 3)
    keep = np.ones((height, width), dtype=bool)
    for rect in masks:
        x0, y0 = max(0, int(rect.x0) - 2), max(0, int(rect.y0) - 2)
        x1, y1 = min(width, int(rect.x1) + 3), min(height, int(rect.y1) + 3)
        keep[y0:y1, x0:x1] = False
    if not keep.any():
        return {"outside_text_mean_abs_diff": 0.0, "outside_text_changed_ratio": 0.0}
    difference = np.abs(before.astype(np.int16) - after.astype(np.int16)).max(axis=2)
    values = difference[keep]
    return {
        "outside_text_mean_abs_diff": round(float(values.mean()), 4),
        "outside_text_changed_ratio": round(float((values > 8).mean()), 6),
    }


def _opaque_image_hits(page: pymupdf.Page, rect: pymupdf.Rect) -> set[int]:
    """Return images whose visible (non-transparent) pixels intersect a box."""
    smasks = {item[0]: item[1] for item in page.get_images(full=True)}
    hits: set[int] = set()
    for index, info in enumerate(page.get_image_info(xrefs=True)):
        intersection = rect & pymupdf.Rect(info["bbox"])
        if intersection.is_empty:
            continue
        smask = smasks.get(info.get("xref", 0), 0)
        if not info.get("has-mask") or not smask:
            hits.add(index)
            continue

        mask = pymupdf.Pixmap(page.parent, smask)
        samples = np.frombuffer(mask.samples, dtype=np.uint8).reshape(
            mask.height, mask.width, mask.n
        )[:, :, 0]
        inverse = ~pymupdf.Matrix(*info["transform"])
        # PDF image boxes often include large transparent padding. Sampling the
        # actual alpha mask avoids reporting collisions with invisible pixels.
        visible = False
        for y in np.arange(intersection.y0 + 0.5, intersection.y1, 1.5):
            for x in np.arange(intersection.x0 + 0.5, intersection.x1, 1.5):
                uv = pymupdf.Point(float(x), float(y)) * inverse
                pixel_x = min(mask.width - 1, max(0, int(uv.x * mask.width)))
                pixel_y = min(mask.height - 1, max(0, int(uv.y * mask.height)))
                if samples[pixel_y, pixel_x] > 32:
                    visible = True
                    break
            if visible:
                break
        if visible:
            hits.add(index)
    return hits


def _valid_math_asset(asset: MathAsset) -> tuple[Path | None, dict | None]:
    path = Path(asset.image_path)
    if not path.exists():
        return None, {"type": "math_asset_missing", "asset_id": asset.id}
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != asset.sha256:
        return None, {"type": "math_asset_hash_mismatch", "asset_id": asset.id}
    return path, None


def _renderable_math_asset(
    asset: MathAsset,
) -> tuple[Path | None, str, dict | None]:
    source_path, source_violation = _valid_math_asset(asset)
    if source_violation is not None or source_path is None:
        return None, "missing", source_violation
    if asset.recognition_status != "verified_latex":
        return source_path, "source_fallback", None
    if not asset.latex_render_path or not asset.latex_render_sha256:
        return source_path, "source_fallback", {
            "type": "latex_render_missing_metadata", "asset_id": asset.id
        }
    render_path = Path(asset.latex_render_path)
    if not render_path.exists():
        return source_path, "source_fallback", {
            "type": "latex_render_missing", "asset_id": asset.id
        }
    digest = hashlib.sha256(render_path.read_bytes()).hexdigest()
    if digest != asset.latex_render_sha256:
        return source_path, "source_fallback", {
            "type": "latex_render_hash_mismatch", "asset_id": asset.id
        }
    return render_path, "verified_latex", None


def _uncovered_source_text(page: pymupdf.Page, masks: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """Find source text objects that no OCR/text/math region accounts for."""
    uncovered: list[pymupdf.Rect] = []
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                rect = pymupdf.Rect(span.get("bbox", (0, 0, 0, 0)))
                if rect.is_empty or rect.width < 0.25 or rect.height < 0.25:
                    continue
                coverage = max(
                    ((rect & mask).get_area() / max(rect.get_area(), 0.001) for mask in masks),
                    default=0.0,
                )
                if coverage < 0.72:
                    uncovered.append(rect)
    return uncovered


def _math_region_difference(
    source: pymupdf.Page, candidate: pymupdf.Page, rect: pymupdf.Rect
) -> dict[str, float]:
    matrix = pymupdf.Matrix(2, 2)
    before_pixmap = source.get_pixmap(matrix=matrix, clip=rect, alpha=False)
    after_pixmap = candidate.get_pixmap(matrix=matrix, clip=rect, alpha=False)
    before = np.frombuffer(before_pixmap.samples, dtype=np.uint8)
    after = np.frombuffer(after_pixmap.samples, dtype=np.uint8)
    if before.shape != after.shape or before.size == 0:
        return {"mean_abs_diff": 255.0, "changed_ratio": 1.0}
    difference = np.abs(before.astype(np.int16) - after.astype(np.int16))
    return {
        "mean_abs_diff": round(float(difference.mean()), 4),
        "changed_ratio": round(float((difference > 12).mean()), 6),
    }


def reconstruct_pdf(job: BookJob, destination: Path, report_path: Path) -> tuple[Path, dict]:
    """Remove source text objects, rebuild a translated text layer, then verify it."""
    source = pymupdf.open(job.source_path)
    candidate = pymupdf.open(job.source_path)
    report: dict[str, object] = {"source": job.source_path, "pages": [], "violations": []}

    by_page: dict[int, list[Segment]] = {}
    for segment in job.segments:
        by_page.setdefault(segment.page_number, []).append(segment)
    math_by_page: dict[int, list[MathAsset]] = {}
    for asset in job.math_assets:
        math_by_page.setdefault(asset.page_number, []).append(asset)

    for page_number in range(1, len(candidate) + 1):
        original_page = source[page_number - 1]
        page = candidate[page_number - 1]
        if (job.extractor_version.startswith("hybrid-ocr")
                and page_number > job.extracted_pages):
            report["pages"].append({
                "page": page_number,
                "status": "skipped_unextracted",
                "placed_blocks": 0,
                "math_assets_expected": 0,
                "math_assets_placed": 0,
                "math_latex_placed": 0,
                "math_source_fallback": 0,
                "mixed_math_segments": [],
                "math_asset_comparisons": [],
                "violations": [],
            })
            continue
        segments = by_page.get(page_number, [])
        math_assets = math_by_page.get(page_number, [])
        page_violations: list[dict] = []
        placed, layout_violations = _layout_page(
            segments, page.rect,
            reflow=not job.extractor_version.startswith("hybrid-ocr"),
        )
        page_violations.extend(layout_violations)

        valid_assets: list[tuple[MathAsset, Path, str]] = []
        for asset in math_assets:
            path, mode, violation = _renderable_math_asset(asset)
            if violation is not None:
                page_violations.append(violation)
            if path is not None:
                valid_assets.append((asset, path, mode))

        source_masks = [pymupdf.Rect(*segment.bbox) for segment in segments
                        if segment.bbox and not segment.is_math]
        source_masks.extend(pymupdf.Rect(*asset.bbox) for asset in math_assets)
        uncovered = _uncovered_source_text(original_page, source_masks)
        if uncovered:
            page_violations.append({
                "type": "uncovered_source_text",
                "count": len(uncovered),
                "sample_bboxes": [tuple(round(value, 2) for value in rect) for rect in uncovered[:5]],
            })

        # Physically remove source text while explicitly preserving images and line art.
        for segment in segments:
            if segment.bbox and not segment.is_math:
                page.add_redact_annot(pymupdf.Rect(*segment.bbox), fill=None, cross_out=False)
        # Math is removed as text, then restored from verified LaTeX or source evidence.
        for asset, _, _ in valid_assets:
            page.add_redact_annot(pymupdf.Rect(*asset.bbox), fill=None, cross_out=False)
        if any(segment.bbox and not segment.is_math for segment in segments) or valid_assets:
            page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                                  graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                                  text=pymupdf.PDF_REDACT_TEXT_REMOVE)

        _render_page_text(page, placed, page_violations)
        mixed_math_records, mixed_math_rects = _render_inline_math_segments(
            page,
            segments,
            page_violations,
            [pymupdf.Rect(*asset.bbox) for asset in math_assets],
        )
        for asset_index, (asset, path, mode) in enumerate(valid_assets):
            rect = pymupdf.Rect(*asset.bbox)
            try:
                if mode == "verified_latex" and path.suffix.lower() == ".pdf":
                    vector_document = pymupdf.open(path)
                    try:
                        page.show_pdf_page(
                            rect, vector_document, 0, overlay=True, keep_proportion=True
                        )
                    finally:
                        vector_document.close()
                else:
                    page.insert_image(rect, filename=str(path), overlay=True)
            except Exception as error:
                source_path = Path(asset.image_path)
                page.insert_image(rect, filename=str(source_path), overlay=True)
                valid_assets[asset_index] = (asset, source_path, "source_fallback")
                page_violations.append({
                    "type": "latex_vector_insert_failed",
                    "asset_id": asset.id,
                    "error_type": type(error).__name__,
                })

        math_comparisons: list[dict] = []
        for asset, _, mode in valid_assets:
            difference = _math_region_difference(
                original_page, page, pymupdf.Rect(*asset.bbox)
            )
            math_comparisons.append({
                "asset_id": asset.id,
                "render_mode": mode,
                "latex_visual_similarity": asset.latex_visual_similarity,
                **difference,
            })
            # Rasterization introduces small antialiasing changes. These limits catch
            # a missing, shifted, or grossly altered crop rather than harmless edges.
            if (
                mode == "source_fallback"
                and (
                    difference["mean_abs_diff"] > 45
                    or difference["changed_ratio"] > 0.35
                )
            ):
                page_violations.append({
                    "type": "math_pixel_mismatch", "asset_id": asset.id, **difference,
                })

        untranslated = [s.id for s in segments if not s.is_math and not s.translated_text]
        pending = [s.id for s in segments if s.review_status == "pending"]
        for segment_id in untranslated:
            page_violations.append({"type": "untranslated", "segment_id": segment_id})
        for segment_id in pending:
            page_violations.append({"type": "pending_review", "segment_id": segment_id})

        for item in placed:
            original_hits = _opaque_image_hits(original_page, item.source_rect)
            target_hits = _opaque_image_hits(original_page, item.target_rect)
            if target_hits - original_hits:
                page_violations.append({"type": "new_image_collision", "segment_id": item.segment.id})
            for asset in math_assets:
                intersection = item.target_rect & pymupdf.Rect(*asset.bbox)
                if not intersection.is_empty and intersection.height > 4.0 and intersection.width > 2.0:
                    page_violations.append({
                        "type": "math_asset_collision",
                        "segment_id": item.segment.id,
                        "asset_id": asset.id,
                    })

        # Every removed source box must be masked, including untranslated text;
        # otherwise background QA can accidentally hide a missing translation.
        masks = [pymupdf.Rect(*segment.bbox) for segment in segments
                 if segment.bbox and not segment.is_math]
        masks.extend(pymupdf.Rect(*asset.bbox) for asset in math_assets)
        masks.extend(item.target_rect for item in placed)
        masks.extend(mixed_math_rects)
        similarity = _background_similarity(original_page, page, masks)
        page_report = {"page": page_number, "placed_blocks": len(placed),
                       "math_assets_expected": len(math_assets),
                       "math_assets_placed": len(valid_assets),
                       "math_latex_placed": sum(
                           mode == "verified_latex" for _, _, mode in valid_assets
                       ),
                       "math_source_fallback": sum(
                           mode == "source_fallback" for _, _, mode in valid_assets
                       ),
                       "mixed_math_segments": mixed_math_records,
                       "math_asset_comparisons": math_comparisons,
                       "background_comparison": similarity, "violations": page_violations}
        report["pages"].append(page_report)
        report["violations"].extend({"page": page_number, **item} for item in page_violations)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_name(f"{destination.stem}.tmp{destination.suffix}")
    candidate.save(str(temp), garbage=4, deflate=True)
    candidate.close()
    source.close()
    candidates = [destination, destination.with_name(
        f"{destination.stem}.latest{destination.suffix}"
    )]
    candidates.extend(destination.with_name(
        f"{destination.stem}.latest-{index}{destination.suffix}"
    ) for index in range(2, 101))
    actual_destination = None
    for candidate_path in candidates:
        try:
            temp.replace(candidate_path)
            actual_destination = candidate_path
            break
        except PermissionError:
            continue
    if actual_destination is None:
        raise PermissionError(
            f"Could not publish {destination.name}; all 100 versioned targets are locked."
        )

    report["output"] = str(actual_destination)
    report["final_ready"] = not bool(report["violations"])
    report["violation_count"] = len(report["violations"])
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return actual_destination, report
