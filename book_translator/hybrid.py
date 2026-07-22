from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import pypdfium2 as pdfium
import pymupdf
from PIL import Image

from .models import MathAsset, Segment


EXTRACTOR_HYBRID_VERSION = "hybrid-ocr-math-latex-v7"


@dataclass(frozen=True)
class OcrLine:
    text: str
    score: float
    bbox: tuple[float, float, float, float]


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def run_ocr_layout_isolated(
    image: Image.Image,
    page_number: int,
    work_dir: Path,
    timeout_seconds: float,
) -> tuple[dict, int]:
    """Run positioned OCR in a killable process and return its typed JSON payload."""
    work_dir.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}-{page_number:04d}"
    image_path = work_dir / f".{token}.layout.png"
    output_path = work_dir / f".{token}.layout.json"
    image.save(image_path, format="PNG")
    last_error: Exception | None = None
    try:
        for attempt in range(2):
            output_path.unlink(missing_ok=True)
            try:
                subprocess.run(
                    [sys.executable, "-m", "book_translator.ocr_worker",
                     str(image_path), str(output_path)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                )
                payload = json.loads(output_path.read_text(encoding="utf-8"))
                if not isinstance(payload.get("lines"), list):
                    raise ValueError("OCR worker returned no positioned lines.")
                return payload, attempt
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError,
                    FileNotFoundError, OSError, ValueError, json.JSONDecodeError) as error:
                last_error = error
                print(
                    f"  Retry positioned OCR page {page_number} after "
                    f"{type(error).__name__} ({attempt + 1}/1)...",
                    flush=True,
                )
        raise RuntimeError(
            f"Positioned OCR failed twice on page {page_number}: {last_error}"
        ) from last_error
    finally:
        image_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)


_STATEMENT_PREFIX = re.compile(
    r"^\s*(?:theorem|lemma|corollary|proposition|identity|formula|algorithm)\b",
    re.I,
)
_ALGORITHM_STEP = re.compile(r"^\s*[A-Z]\d+[a-z]?\.\s*(?:\[[^]]+\])?", re.I)
def classify_math_statement(text: str) -> str | None:
    """Conservatively identify lines that must bypass translation and rendering."""
    normalized = " ".join(text.split())
    if not normalized:
        return None
    compact = re.sub(r"\s+", "", normalized)
    # Binary labels and wildcard paths are data embedded in technical diagrams,
    # not prose. Reconstructing their rotated OCR boxes as horizontal text both
    # changes their meaning and grossly inflates their apparent font size.
    if re.fullmatch(r"[01*?]+", compact):
        return "diagram_notation"
    if _STATEMENT_PREFIX.search(normalized):
        return "named_math_statement"
    if _ALGORITHM_STEP.search(normalized):
        return "algorithm_statement"
    if re.search(r"^\s*(?:for|set|while|if|repeat)\s+[A-Za-z][A-Za-z0-9′']*\s*(?:=|←|<|>|≤|≥|until)", normalized, re.I):
        return "math_instruction"
    if re.search(r"^\s*repeat\s+until\b", normalized, re.I):
        return "math_instruction"
    if re.search(r"^\s*visit\s+(?:the\s+)?combination\b", normalized, re.I):
        return "math_instruction"
    if re.fullmatch(r"\(?\d{1,3}\)?", normalized):
        return "equation_or_folio_number"

    operators = len(re.findall(r"[=<>≤≥≠≈≡←→↔∑∏∫√∞±×÷∈∉⊂⊆∪∩]", normalized))
    primes_or_scripts = len(re.findall(r"[′″^_]|[⁰¹²³⁴⁵⁶⁷⁸⁹]", normalized))
    functions = len(re.findall(r"\b(?:sin|cos|tan|log|ln|lim|max|min)\s*\(", normalized, re.I))
    words = re.findall(r"[A-Za-z]{2,}", normalized)
    assignments = bool(re.search(r"\b[A-Za-z][A-Za-z0-9′']*\s*(?:←|:=|=)", normalized))
    math_tokens = re.findall(
        r"\b(?:[A-Za-z]{1,2}(?:\d|[+−-]\d)[A-Za-z0-9+−-]*|[A-Za-z]\d[A-Za-z0-9]*)\b",
        normalized,
    )

    if operators >= 2:
        return "operator_dense"
    if assignments and (primes_or_scripts or len(words) <= 5):
        return "assignment"
    if functions or (primes_or_scripts >= 2 and operators >= 1):
        return "formula"
    if len(math_tokens) >= 2 and re.search(r"\.\s*\.\s*\.|[−+]|\d", normalized):
        return "inline_variable_sequence"
    if re.search(r"\b[A-Za-z]{1,2}\s*(?:\.\s*){2,}[A-Za-z]{1,2}\d?\b", normalized):
        return "inline_variable_sequence"
    if len(re.findall(r"[α-ωΑ-Ω]", normalized)) >= 2:
        return "symbolic_statement"
    # Numeric tables / sequences are mathematical data even without an equals sign.
    digits = sum(character.isdigit() for character in normalized)
    if digits >= 10 and digits / max(1, len(normalized)) >= 0.28:
        return "numeric_sequence"
    return None


def _quad_to_pdf_bbox(
    box: list[list[float]], image_size: tuple[int, int], page_rect: pymupdf.Rect
) -> tuple[float, float, float, float]:
    xs = [float(point[0]) for point in box]
    ys = [float(point[1]) for point in box]
    scale_x = page_rect.width / image_size[0]
    scale_y = page_rect.height / image_size[1]
    padding_x, padding_y = 1.0, 0.8
    return (
        max(page_rect.x0, min(xs) * scale_x - padding_x),
        max(page_rect.y0, min(ys) * scale_y - padding_y),
        min(page_rect.x1, max(xs) * scale_x + padding_x),
        min(page_rect.y1, max(ys) * scale_y + padding_y),
    )


def _snap_to_source_geometry(
    bbox: tuple[float, float, float, float], source_spans: list[pymupdf.Rect]
) -> tuple[float, float, float, float]:
    rect = pymupdf.Rect(*bbox)
    matched: set[int] = set()
    # A superscript can sit just outside the OCR quad. Repeating to a small
    # fixed point lets adjacent baseline spans bridge the gap to that mark.
    for _ in range(4):
        additions: list[tuple[int, pymupdf.Rect]] = []
        for index, span in enumerate(source_spans):
            if index in matched:
                continue
            vertical = max(0.0, min(rect.y1, span.y1) - max(rect.y0, span.y0))
            if vertical / max(0.1, min(rect.height, span.height)) < 0.28:
                continue
            horizontal_gap = max(0.0, max(rect.x0, span.x0) - min(rect.x1, span.x1))
            if horizontal_gap <= 24.0:
                additions.append((index, span))
        if not additions:
            break
        for index, span in additions:
            matched.add(index)
            rect |= span
    if matched:
        rect += (-0.6, -0.4, 0.6, 0.4)
    return (rect.x0, rect.y0, rect.x1, rect.y1)


def _payload_lines(
    payload: dict,
    image_size: tuple[int, int],
    page_rect: pymupdf.Rect,
    source_spans: list[pymupdf.Rect] | None = None,
) -> list[OcrLine]:
    raw_lines: list[tuple[str, float, pymupdf.Rect]] = []
    for raw in payload.get("lines", []):
        text = str(raw.get("text", "")).strip()
        box = raw.get("box")
        if not text or not isinstance(box, list) or len(box) < 4:
            continue
        raw_lines.append((
            text,
            float(raw.get("score", 0.0)),
            pymupdf.Rect(*_quad_to_pdf_bbox(box, image_size, page_rect)),
        ))

    assigned: list[list[pymupdf.Rect]] = [[] for _ in raw_lines]
    if source_spans:
        for span in source_spans:
            candidates: list[tuple[float, int]] = []
            for index, (_, _, rect) in enumerate(raw_lines):
                vertical = max(0.0, min(rect.y1, span.y1) - max(rect.y0, span.y0))
                if vertical / max(0.1, min(rect.height, span.height)) < 0.28:
                    continue
                horizontal_gap = max(0.0, max(rect.x0, span.x0) - min(rect.x1, span.x1))
                if horizontal_gap > 36.0:
                    continue
                center_distance = abs(
                    (rect.x0 + rect.x1) * 0.5 - (span.x0 + span.x1) * 0.5
                )
                score = horizontal_gap * 4.0 + center_distance * 0.02
                candidates.append((score, index))
            if candidates:
                assigned[min(candidates)[1]].append(span)

    lines: list[OcrLine] = []
    for index, (text, score, base_rect) in enumerate(raw_lines):
        rect = pymupdf.Rect(base_rect)
        for span in assigned[index]:
            rect |= span
        if assigned[index]:
            rect += (-0.6, -0.4, 0.6, 0.4)
        lines.append(OcrLine(
            text=text, score=score,
            bbox=(rect.x0, rect.y0, rect.x1, rect.y1),
        ))
    return sorted(lines, key=lambda line: (line.bbox[1], line.bbox[0]))


def _group_prose_lines(
    lines: Iterable[OcrLine], page_number: int, barriers: Iterable[OcrLine] = ()
) -> list[Segment]:
    barrier_boxes = [line.bbox for line in barriers]
    blocks: list[list[OcrLine]] = []
    for line in lines:
        if not blocks:
            blocks.append([line])
            continue
        previous = blocks[-1][-1]
        previous_height = previous.bbox[3] - previous.bbox[1]
        vertical_gap = line.bbox[1] - previous.bbox[3]
        left_delta = abs(line.bbox[0] - blocks[-1][0].bbox[0])
        barrier_between = any(
            box[1] < line.bbox[1] and box[3] > previous.bbox[3]
            for box in barrier_boxes
        )
        same_paragraph = (
            not barrier_between
            and vertical_gap <= max(3.0, previous_height * 0.55)
            and left_delta <= 24.0
        )
        if same_paragraph:
            blocks[-1].append(line)
        else:
            blocks.append([line])

    segments: list[Segment] = []
    for index, block in enumerate(blocks, start=1):
        x0 = min(line.bbox[0] for line in block)
        y0 = min(line.bbox[1] for line in block)
        x1 = max(line.bbox[2] for line in block)
        y1 = max(line.bbox[3] for line in block)
        text = "\n".join(line.text for line in block)
        line_heights = [line.bbox[3] - line.bbox[1] for line in block]
        letters = [character for character in text if character.isalpha()]
        is_heading = bool(letters) and all(character.isupper() for character in letters) and len(letters) >= 4
        geometry_factor = 0.72 if is_heading else 0.62
        font_size = max(6.0, min(24.0, sum(line_heights) / len(line_heights) * geometry_factor))
        source_issues = []
        if min(line.score for line in block) < 0.75:
            source_issues.append("Low-confidence positioned OCR requires review.")
        segments.append(Segment(
            id=f"p{page_number:04d}-h{index:04d}",
            page_number=page_number,
            source_text=text,
            bbox=(x0, y0, x1, y1),
            font_size=font_size,
            is_bold=is_heading,
            source_issues=source_issues,
            qa_status="review" if source_issues else "pending",
            review_status="pending" if source_issues else "not_required",
        ))
    return segments


def _crop_math_asset(
    image: Image.Image,
    line: OcrLine,
    page_rect: pymupdf.Rect,
    asset_path: Path,
) -> str:
    scale_x = image.width / page_rect.width
    scale_y = image.height / page_rect.height
    x0, y0, x1, y1 = line.bbox
    crop_box = (
        max(0, int(round(x0 * scale_x))),
        max(0, int(round(y0 * scale_y))),
        min(image.width, int(round(x1 * scale_x))),
        min(image.height, int(round(y1 * scale_y))),
    )
    asset_path.parent.mkdir(parents=True, exist_ok=True)
    image.crop(crop_box).save(asset_path, format="PNG", optimize=False)
    return hashlib.sha256(asset_path.read_bytes()).hexdigest()


def _separate_prose_and_math(
    segments: list[Segment], assets: list[MathAsset]
) -> list[Segment]:
    """Trim OCR snapping overlap at a shared edge without moving either region."""
    for segment in segments:
        if not segment.bbox:
            continue
        rect = pymupdf.Rect(*segment.bbox)
        for asset in assets:
            math_rect = pymupdf.Rect(*asset.bbox)
            intersection = rect & math_rect
            if intersection.is_empty:
                continue
            vertical_ratio = intersection.height / max(0.1, min(rect.height, math_rect.height))
            horizontal_ratio = intersection.width / max(0.1, min(rect.width, math_rect.width))
            if vertical_ratio >= 0.5:
                if math_rect.x0 >= rect.x0 and math_rect.x0 > rect.x0 + rect.width * 0.5:
                    rect.x1 = min(rect.x1, math_rect.x0 - 0.5)
                elif math_rect.x1 <= rect.x1:
                    rect.x0 = max(rect.x0, math_rect.x1 + 0.5)
            elif horizontal_ratio >= 0.25:
                if math_rect.y0 > rect.y0:
                    rect.y1 = min(rect.y1, math_rect.y0 - 0.3)
                else:
                    rect.y0 = max(rect.y0, math_rect.y1 + 0.3)
        if rect.width > 2 and rect.height > 2:
            segment.bbox = (rect.x0, rect.y0, rect.x1, rect.y1)
    return segments


def extract_hybrid_page(
    source: Path,
    page_number: int,
    cache_dir: Path,
    asset_root: Path,
    timeout_seconds: float = 90.0,
    render_scale: float = 3.0,
) -> tuple[list[Segment], list[MathAsset]]:
    """Extract prose plus hashed math evidence for downstream LaTeX recognition."""
    pdf = pdfium.PdfDocument(str(source))
    fitz_document = pymupdf.open(source)
    try:
        fitz_page = fitz_document[page_number - 1]
        page_rect = fitz_page.rect
        image = pdf[page_number - 1].render(scale=render_scale).to_pil().convert("RGB")
        cache_path = cache_dir / f"page-{page_number:04d}.json"
        if cache_path.exists():
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
        else:
            payload, restarts = run_ocr_layout_isolated(
                image, page_number, cache_dir, timeout_seconds
            )
            payload["page_number"] = page_number
            payload["image_size"] = list(image.size)
            payload["worker_restarts"] = restarts
            _write_json_atomic(cache_path, payload)
        cached_size = tuple(payload.get("image_size", image.size))
        source_spans = [
            pymupdf.Rect(span["bbox"])
            for block in fitz_page.get_text("dict").get("blocks", [])
            for line in block.get("lines", [])
            for span in line.get("spans", [])
            if span.get("bbox")
        ]
        lines = _payload_lines(payload, cached_size, page_rect, source_spans)
        prose: list[OcrLine] = []
        math_lines: list[OcrLine] = []
        assets: list[MathAsset] = []
        math_index = 1
        carry_one_line = False
        previous_reason: str | None = None
        for line in lines:
            independent_reason = (
                "low_confidence_source_image"
                if line.score < 0.75
                else classify_math_statement(line.text)
            )
            reason = independent_reason
            if reason is None and carry_one_line:
                reason = "math_statement_continuation"
            elif (reason is None and previous_reason == "inline_variable_sequence"
                  and len(line.text.strip()) <= 40):
                reason = "math_statement_continuation"
            if reason is None:
                prose.append(line)
                carry_one_line = False
                previous_reason = None
                continue
            math_lines.append(line)
            asset_path = asset_root / f"page-{page_number:04d}" / f"math-{math_index:04d}.png"
            digest = _crop_math_asset(image, line, page_rect, asset_path)
            assets.append(MathAsset(
                id=f"p{page_number:04d}-m{math_index:04d}",
                page_number=page_number,
                bbox=line.bbox,
                image_path=str(asset_path.resolve()),
                sha256=digest,
                source_text=line.text,
                detection_reason=reason,
                recognition_status=(
                    "source_fallback"
                    if reason == "diagram_notation"
                    else "pending"
                ),
            ))
            math_index += 1
            carry_one_line = bool(
                independent_reason in {"algorithm_statement", "named_math_statement"}
                and not re.search(r"[.!?;:]\s*$", line.text)
            )
            previous_reason = reason
        segments = _group_prose_lines(prose, page_number, math_lines)
        return _separate_prose_and_math(segments, assets), assets
    finally:
        fitz_document.close()


def extract_hybrid_document(
    source: Path,
    cache_dir: Path,
    asset_root: Path,
    *,
    page_limit: int | None = None,
    timeout_seconds: float = 90.0,
    page_event_callback: Callable[[int, str, dict], None] | None = None,
) -> tuple[list[Segment], list[MathAsset], int]:
    total = len(pdfium.PdfDocument(str(source)))
    count = total if page_limit is None else min(page_limit, total)
    segments: list[Segment] = []
    assets: list[MathAsset] = []
    for page_number in range(1, count + 1):
        print(f"  Positioned OCR page {page_number}/{count}", flush=True)
        if page_event_callback is not None:
            page_event_callback(page_number, "ocr_started", {"transcription_source": "none"})
        page_segments, page_assets = extract_hybrid_page(
            source, page_number, cache_dir, asset_root, timeout_seconds
        )
        segments.extend(page_segments)
        assets.extend(page_assets)
        if page_event_callback is not None:
            page_event_callback(page_number, "local_ocr_ready", {
                "transcription_source": "local_ocr",
                "segments_total": len(page_segments),
            })
    return segments, assets, count
