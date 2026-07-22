from __future__ import annotations

import re
import os
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Callable

import pypdfium2 as pdfium
from pypdf import PdfReader
import pdfplumber
import pymupdf

from .models import PageText, Segment


EXTRACTOR_TEXT_VERSION = "scene-text-v1"
EXTRACTOR_OCR_VERSION = "layout-ocr-v1"


def _run_local_ocr_isolated(
    image, page_number: int, work_dir: Path | None, timeout_seconds: float
) -> tuple[str, int]:
    """Run OCR outside the orchestrator so a native-library hang is killable."""
    directory = work_dir or Path(tempfile.gettempdir())
    directory.mkdir(parents=True, exist_ok=True)
    token = f"{os.getpid()}-{page_number:04d}"
    image_path = directory / f".{token}.ocr.png"
    output_path = directory / f".{token}.ocr.txt"
    image.save(image_path, format="PNG")
    last_error: Exception | None = None
    try:
        for attempt in range(2):
            output_path.unlink(missing_ok=True)
            try:
                subprocess.run(
                    [sys.executable, "-m", "book_translator.ocr_worker",
                     str(image_path), str(output_path)],
                    check=True, capture_output=True, text=True,
                    timeout=timeout_seconds,
                )
                return output_path.read_text(encoding="utf-8").strip(), attempt
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError,
                    FileNotFoundError, OSError) as error:
                last_error = error
                print(
                    f"  Retry local OCR page {page_number} after {type(error).__name__} "
                    f"({attempt + 1}/1)...", flush=True,
                )
        raise RuntimeError(
            f"Local OCR failed twice on page {page_number}: {last_error}"
        ) from last_error
    finally:
        image_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)


def looks_like_math_block(text: str, font_name: str | None = None) -> bool:
    font = font_name or ""
    if re.search(r"(?:math|cmmi|cmsy|cmex|manfnt|symbol)", font, re.I):
        return True
    signals = re.findall(
        r"[=<>±×÷∑∫√∞≤≥]|\b(?:sin|cos|tan|log|lim)\s*\(|[A-Za-z]\s*[_^]\s*[{(]?",
        text,
    )
    return len(signals) >= 2 and len(text) <= 200


def _group_words_into_blocks(words: list[dict], page_number: int) -> list[Segment]:
    """Turn positioned PDF words into paragraph-like translation blocks."""
    if not words:
        return []
    lines: list[list[dict]] = []
    for word in sorted(words, key=lambda w: (round(float(w["top"]) / 3), float(w["x0"]))):
        center = (float(word["top"]) + float(word["bottom"])) / 2
        line = next((row for row in reversed(lines[-4:]) if abs(
            center - sum((float(x["top"]) + float(x["bottom"])) / 2 for x in row) / len(row)
        ) <= max(3.0, float(word.get("height", 10)) * 0.45)), None)
        if line is None:
            lines.append([word])
        else:
            line.append(word)

    math_font_pattern = re.compile(r"(?:math|cmmi|cmsy|cmex|manfnt|symbol)", re.I)
    blocks: list[list[dict]] = []
    for line in lines:
        line.sort(key=lambda w: float(w["x0"]))
        top, bottom = min(float(w["top"]) for w in line), max(float(w["bottom"]) for w in line)
        if blocks:
            previous = blocks[-1]
            previous_bottom = max(float(w["bottom"]) for w in previous)
            left = min(float(w["x0"]) for w in line)
            previous_left = min(float(w["x0"]) for w in previous)
            font = sum(float(w.get("size", 10)) for w in line) / len(line)
            previous_font = sum(float(w.get("size", 10)) for w in previous) / len(previous)
            line_has_math = any(math_font_pattern.search(str(w.get("fontname", ""))) for w in line)
            previous_has_math = any(math_font_pattern.search(str(w.get("fontname", ""))) for w in previous)
            same_block = (not line_has_math and not previous_has_math
                          and top - previous_bottom <= max(font, previous_font) * 1.15
                          and abs(left - previous_left) <= 24)
        else:
            same_block = False
        if same_block:
            blocks[-1].extend(line)
        else:
            blocks.append(list(line))

    segments: list[Segment] = []
    for index, block in enumerate(blocks, start=1):
        # Reconstruct lines rather than flattening all page text.
        rows: dict[int, list[dict]] = {}
        for word in block:
            key = round(float(word["top"]) / 3)
            rows.setdefault(key, []).append(word)
        text = "\n".join(" ".join(w["text"] for w in sorted(row, key=lambda x: float(x["x0"]))) for _, row in sorted(rows.items()))
        sizes = [float(w.get("size", 10)) for w in block]
        fonts = [str(w.get("fontname", "")).lower() for w in block]
        primary_font = str(block[0].get("fontname", ""))
        math_words = sum(bool(math_font_pattern.search(font)) for font in fonts)
        raw_color = block[0].get("non_stroking_color", (0, 0, 0))
        if isinstance(raw_color, (int, float)):
            color = (float(raw_color),) * 3
        elif isinstance(raw_color, (tuple, list)) and len(raw_color) >= 3:
            color = tuple(float(v) for v in raw_color[:3])
        else:
            color = (0.0, 0.0, 0.0)
        segments.append(Segment(
            id=f"p{page_number:04d}-b{index:04d}", page_number=page_number,
            source_text=text, bbox=(min(float(w["x0"]) for w in block), min(float(w["top"]) for w in block),
                                    max(float(w["x1"]) for w in block), max(float(w["bottom"]) for w in block)),
            font_size=sum(sizes) / len(sizes), is_bold=any("bold" in f for f in fonts),
            font_name=primary_font,
            is_italic=any(any(marker in f for marker in ("italic", "oblique", "slant")) for f in fonts),
            is_underlined=any(bool(w.get("underlined", False)) for w in block),
            is_math=math_words > 0 or looks_like_math_block(text, primary_font),
            text_color=color,
        ))
    return segments


def extract_layout_segments(path: Path, page_limit: int | None = None) -> list[Segment]:
    """Extract semantic text frames with span-level typography from the PDF scene."""
    if pdf_requires_ocr(path):
        pages = extract_pdf(path, page_limit=page_limit, force_ocr=True)
        return segment_pages(pages, 4500)
    segments: list[Segment] = []
    document = pymupdf.open(path)
    count = len(document) if page_limit is None else min(page_limit, len(document))
    for page_number in range(1, count + 1):
        page = document[page_number - 1]
        block_frames: list[dict] = []
        for block in page.get_text("dict", sort=True).get("blocks", []):
            if block.get("type") != 0:
                continue
            lines: list[str] = []
            spans: list[dict] = []
            for line in block.get("lines", []):
                line_spans = line.get("spans", [])
                spans.extend(line_spans)
                line_text = "".join(span.get("text", "") for span in line_spans).strip()
                if line_text:
                    lines.append(line_text)
            if not lines or not spans:
                continue
            first = spans[0]
            flags = int(first.get("flags", 0))
            color_value = int(first.get("color", 0))
            block_frames.append({
                "bbox": pymupdf.Rect(block["bbox"]), "text": "\n".join(lines),
                "font_size": float(first.get("size", 10)), "font_name": str(first.get("font", "")),
                "is_bold": bool(flags & (1 << 4)), "is_italic": bool(flags & (1 << 1)),
                "color": (((color_value >> 16) & 255) / 255,
                          ((color_value >> 8) & 255) / 255, (color_value & 255) / 255),
                "is_math": any(looks_like_math_block(span.get("text", ""), span.get("font", ""))
                               for span in spans),
            })

        merged: list[dict] = []
        for frame in sorted(block_frames, key=lambda item: (item["bbox"].y0, item["bbox"].x0)):
            candidates: list[tuple[float, dict]] = []
            for previous in merged:
                a, b = previous["bbox"], frame["bbox"]
                overlap = max(0.0, min(a.x1, b.x1) - max(a.x0, b.x0)) / max(1.0, min(a.width, b.width))
                gap = b.y0 - a.y1
                size_delta = abs(previous["font_size"] - frame["font_size"]) / max(previous["font_size"], 1)
                same_style = (previous["is_bold"], previous["is_italic"], previous["is_math"]) == (
                    frame["is_bold"], frame["is_italic"], frame["is_math"])
                paragraph_break = bool(re.search(r"[.!?][\"')\]]?$", previous["text"])) and gap > frame["font_size"] * 0.35
                if (overlap >= 0.48 and -6 <= gap <= frame["font_size"] * 0.85
                        and size_delta <= 0.16 and same_style and not paragraph_break):
                    candidates.append((abs(gap), previous))
            if candidates:
                previous = min(candidates, key=lambda item: item[0])[1]
                previous["bbox"] |= frame["bbox"]
                previous["text"] += "\n" + frame["text"]
            else:
                merged.append(frame)

        merged.sort(key=lambda item: (item["bbox"].y0, item["bbox"].x0))

        for index, frame in enumerate(merged, start=1):
            rect = frame["bbox"]
            segments.append(Segment(
                id=f"p{page_number:04d}-f{index:04d}", page_number=page_number,
                source_text=frame["text"], bbox=(rect.x0, rect.y0, rect.x1, rect.y1),
                font_size=frame["font_size"], font_name=frame["font_name"],
                is_bold=frame["is_bold"], is_italic=frame["is_italic"],
                is_math=frame["is_math"], text_color=frame["color"],
            ))
    document.close()
    return segments


def looks_corrupted(text: str) -> bool:
    """Detect PDFs whose embedded fonts have no usable Unicode mapping."""
    if not text.strip():
        return True
    glyph_codes = re.findall(r"/(?:[A-Z0-9]{2})|\(cid:\d+\)", text)
    encoded_chars = sum(len(token) for token in glyph_codes)
    return len(glyph_codes) >= 10 and encoded_chars / max(len(text), 1) > 0.25


def pdf_requires_ocr(path: Path, sample_pages: int = 3) -> bool:
    reader = PdfReader(str(path))
    for page in reader.pages[:sample_pages]:
        if looks_corrupted(page.extract_text() or ""):
            return True
    return False


def pdf_page_count(path: Path) -> int:
    return len(PdfReader(str(path)).pages)


def extract_pdf(
    path: Path,
    *,
    page_limit: int | None = None,
    force_ocr: bool = False,
    page_text_refiner: Callable[[int, bytes, str], str] | None = None,
    page_cache_dir: Path | None = None,
    page_event_callback: Callable[[int, str, dict], None] | None = None,
    local_ocr_timeout_seconds: float = 90.0,
) -> list[PageText]:
    reader = PdfReader(str(path))
    total = len(reader.pages)
    count = total if page_limit is None else min(page_limit, total)
    pages: list[PageText] = []
    pdf_document: pdfium.PdfDocument | None = None
    ocr_announced = False
    if page_cache_dir is not None:
        page_cache_dir.mkdir(parents=True, exist_ok=True)

    for index, page in enumerate(reader.pages[:count], start=1):
        cache_path = (
            page_cache_dir / f"page-{index:04d}.txt"
            if page_cache_dir is not None
            else None
        )
        if cache_path is not None and cache_path.exists():
            text = cache_path.read_text(encoding="utf-8").strip()
            pages.append(PageText(page_number=index, text=text))
            if page_event_callback is not None:
                marker = cache_path.with_suffix(".review.json")
                page_event_callback(index, "ocr_fallback" if marker.exists() else "vision_verified", {
                    "transcription_source": "local_ocr" if marker.exists() else "vision",
                })
            print(f"  Cached transcription page {index}/{count}")
            continue

        text = (page.extract_text() or "").strip()
        if force_ocr or looks_corrupted(text):
            if page_event_callback is not None:
                page_event_callback(index, "ocr_started", {"transcription_source": "none"})
            if not ocr_announced:
                print("  PDF font encoding is unusable; switching to local OCR.")
                ocr_announced = True
            if pdf_document is None:
                pdf_document = pdfium.PdfDocument(str(path))
            print(f"  OCR page {index}/{count}")
            image = pdf_document[index - 1].render(scale=3).to_pil()
            try:
                text, ocr_restarts = _run_local_ocr_isolated(
                    image, index,
                    page_cache_dir if page_cache_dir is not None else None,
                    local_ocr_timeout_seconds,
                )
            except Exception as error:
                if page_event_callback is not None:
                    page_event_callback(index, "failed", {
                        "last_error": f"{type(error).__name__}: {error}"[:2000],
                    })
                raise
            if page_event_callback is not None:
                page_event_callback(index, "local_ocr_ready", {
                    "transcription_source": "local_ocr",
                    "last_error": (
                        f"Local OCR worker restarted {ocr_restarts} time(s)."
                        if ocr_restarts else None
                    ),
                })
            if page_text_refiner is not None:
                image_buffer = BytesIO()
                image.save(image_buffer, format="PNG")
                print(f"  Vision verification page {index}/{count}")
                try:
                    text = page_text_refiner(index, image_buffer.getvalue(), text)
                except Exception as error:
                    if page_event_callback is not None:
                        page_event_callback(index, "failed", {
                            "last_error": f"{type(error).__name__}: {error}"[:2000],
                        })
                    raise
        if cache_path is not None:
            cache_path.write_text(text, encoding="utf-8")
        if page_event_callback is not None:
            marker = cache_path.with_suffix(".review.json") if cache_path is not None else None
            fallback = bool(marker and marker.exists())
            page_event_callback(index, "ocr_fallback" if fallback else "vision_verified", {
                "transcription_source": "local_ocr" if fallback else "vision",
                "last_error": None,
            })
        pages.append(PageText(page_number=index, text=text))
    if not any(page.text for page in pages):
        raise ValueError(
            "No text could be extracted, including with OCR. Check the PDF image quality."
        )
    return pages


def _paragraphs(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    chunks = re.split(r"\n\s*\n|(?<=[.!?])\n(?=[A-Z0-9])", normalized)
    return [re.sub(r"\s+", " ", chunk).strip() for chunk in chunks if chunk.strip()]


def segment_pages(pages: list[PageText], max_chars: int) -> list[Segment]:
    segments: list[Segment] = []
    sequence = 1
    for page in pages:
        buffer: list[str] = []
        size = 0
        for paragraph in _paragraphs(page.text):
            if buffer and size + len(paragraph) + 2 > max_chars:
                segments.append(
                    Segment(
                        id=f"p{page.page_number:04d}-s{sequence:05d}",
                        page_number=page.page_number,
                        source_text="\n\n".join(buffer),
                    )
                )
                sequence += 1
                buffer, size = [], 0

            # Hard-split unusually long paragraphs so one request stays bounded.
            while len(paragraph) > max_chars:
                head, paragraph = paragraph[:max_chars], paragraph[max_chars:]
                if buffer:
                    head = "\n\n".join(buffer + [head])
                    buffer, size = [], 0
                segments.append(
                    Segment(
                        id=f"p{page.page_number:04d}-s{sequence:05d}",
                        page_number=page.page_number,
                        source_text=head,
                    )
                )
                sequence += 1

            if paragraph:
                buffer.append(paragraph)
                size += len(paragraph) + 2

        if buffer:
            segments.append(
                Segment(
                    id=f"p{page.page_number:04d}-s{sequence:05d}",
                    page_number=page.page_number,
                    source_text="\n\n".join(buffer),
                )
            )
            sequence += 1
    return segments
