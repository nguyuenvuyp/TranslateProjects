from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .models import FormulaRecognition, MathAsset


MIN_LATEX_CONFIDENCE = 0.82
MIN_VISUAL_SIMILARITY = 0.08
_FORBIDDEN_LATEX = re.compile(
    r"\\(?:documentclass|usepackage|begin|end|input|include|write|openout|read|"
    r"catcode|csname|newcommand|renewcommand|def|loop|repeat|special|href|url)\b",
    re.IGNORECASE,
)


def normalize_latex(value: str) -> str:
    latex = value.strip()
    wrappers = (("$", "$"), (r"\(", r"\)"), (r"\[", r"\]"))
    for left, right in wrappers:
        if latex.startswith(left) and latex.endswith(right) and len(latex) > len(left) + len(right):
            latex = latex[len(left):-len(right)].strip()
            break
    return latex


def inline_latex_spans(value: str) -> list[str]:
    return re.findall(r"(?<!\\)\$([^$\n]+?)(?<!\\)\$", value)


def _balanced_braces(value: str) -> bool:
    depth = 0
    escaped = False
    for character in value:
        if escaped:
            escaped = False
            continue
        if character == "\\":
            escaped = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _source_numbers_preserved(source: str, latex: str) -> bool:
    source_numbers = re.findall(r"\d+(?:[.,]\d+)*", source)
    latex_numbers = re.findall(r"\d+(?:[.,]\d+)*", latex)
    return all(latex_numbers.count(number) >= source_numbers.count(number) for number in set(source_numbers))


def _ink_canvas(image: Image.Image, size: tuple[int, int] = (512, 128)) -> np.ndarray:
    grayscale = ImageOps.grayscale(image)
    ink = ImageOps.invert(grayscale)
    mask = ink.point(lambda value: 255 if value > 32 else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return np.zeros((size[1], size[0]), dtype=np.uint8)
    cropped = mask.crop(bbox)
    contained = ImageOps.contain(cropped, size, Image.Resampling.LANCZOS)
    canvas = Image.new("L", size, 0)
    canvas.paste(
        contained,
        ((size[0] - contained.width) // 2, (size[1] - contained.height) // 2),
    )
    return np.asarray(canvas) > 64


def visual_similarity(source_path: Path, rendered_path: Path) -> float:
    with Image.open(source_path) as source_image, Image.open(rendered_path) as rendered_image:
        source = _ink_canvas(source_image.convert("RGB"))
        rendered = _ink_canvas(rendered_image.convert("RGB"))
    union = np.logical_or(source, rendered).sum()
    if not union:
        return 0.0
    best = 0.0
    for y_shift in range(-3, 4):
        for x_shift in range(-3, 4):
            shifted = np.roll(rendered, (y_shift, x_shift), axis=(0, 1))
            intersection = np.logical_and(source, shifted).sum()
            best = max(best, float(intersection / union))
    return round(best, 6)


def render_mathtext(latex: str, destination: Path, *, font_size: float = 12.0) -> None:
    # Imported lazily so inspect/OCR-only commands do not pay Matplotlib startup cost.
    from matplotlib.font_manager import FontProperties
    from matplotlib.mathtext import MathTextParser, math_to_image

    expression = f"${latex}$"
    MathTextParser("agg").parse(expression, dpi=300)
    destination.parent.mkdir(parents=True, exist_ok=True)
    output_format = destination.suffix.lower().lstrip(".") or "png"
    if output_format not in {"png", "pdf", "svg"}:
        raise ValueError(f"Unsupported math render format: {output_format}")
    temp = destination.with_name(
        f"{destination.stem}.tmp{destination.suffix}"
    )
    math_to_image(
        expression,
        temp,
        prop=FontProperties(size=max(6.0, min(48.0, font_size))),
        dpi=300,
        format=output_format,
        color="black",
    )
    temp.replace(destination)


def validate_mixed_mathtext(value: str) -> list[str]:
    from matplotlib.font_manager import FontProperties
    from matplotlib.mathtext import MathTextParser

    errors: list[str] = []
    spans = inline_latex_spans(value)
    if not spans:
        errors.append("mixed_row_has_no_latex_span")
    if value.count("$") != len(spans) * 2:
        errors.append("unbalanced_math_delimiters")
    for latex in spans:
        if _FORBIDDEN_LATEX.search(latex):
            errors.append("forbidden_latex_command")
        if not _balanced_braces(latex):
            errors.append("unbalanced_braces")
    if not errors:
        try:
            MathTextParser("agg").parse(
                value,
                dpi=200,
                prop=FontProperties(family="DejaVu Serif", size=12),
            )
        except Exception as error:
            errors.append(f"mixed_latex_render_failed:{type(error).__name__}")
    return list(dict.fromkeys(errors))


def render_mixed_mathtext_bytes(
    value: str,
    *,
    font_size: float,
    bold: bool = False,
    italic: bool = False,
    color: str = "black",
    dpi: int = 300,
) -> tuple[bytes, tuple[float, float]]:
    from matplotlib.font_manager import FontProperties
    from matplotlib.mathtext import MathTextParser, math_to_image

    properties = FontProperties(
        family="DejaVu Serif",
        size=max(6.0, min(48.0, font_size)),
        weight="bold" if bold else "normal",
        style="italic" if italic else "normal",
    )
    MathTextParser("agg").parse(value, dpi=dpi, prop=properties)
    buffer = io.BytesIO()
    math_to_image(
        value,
        buffer,
        prop=properties,
        dpi=dpi,
        format="pdf",
        color=color,
    )
    data = buffer.getvalue()
    import pymupdf
    document = pymupdf.open(stream=data, filetype="pdf")
    try:
        size = (float(document[0].rect.width), float(document[0].rect.height))
    finally:
        document.close()
    return data, size


def apply_formula_recognition(
    asset: MathAsset,
    recognition: FormulaRecognition,
    render_root: Path,
    *,
    minimum_confidence: float = MIN_LATEX_CONFIDENCE,
    minimum_visual_similarity: float = MIN_VISUAL_SIMILARITY,
) -> MathAsset:
    asset.content_kind = recognition.kind
    asset.latex_confidence = recognition.confidence
    asset.recognition_notes = recognition.notes
    asset.latex_validation_errors = []
    asset.latex = None
    asset.latex_render_path = None
    asset.latex_render_sha256 = None
    asset.latex_visual_similarity = None

    if recognition.kind != "formula":
        asset.recognition_status = (
            "review" if recognition.kind in {"mixed", "uncertain"} else "source_fallback"
        )
        return asset

    latex = normalize_latex(recognition.latex or "")
    errors: list[str] = []
    if not latex:
        errors.append("empty_latex")
    if len(latex) > 4000:
        errors.append("latex_too_long")
    if _FORBIDDEN_LATEX.search(latex):
        errors.append("forbidden_latex_command")
    if not _balanced_braces(latex):
        errors.append("unbalanced_braces")
    if not _source_numbers_preserved(asset.source_text, latex):
        errors.append("source_numbers_changed")
    if recognition.confidence < minimum_confidence:
        errors.append("low_recognition_confidence")

    asset.latex = latex or None
    render_path = render_root / f"page-{asset.page_number:04d}" / f"{asset.id}.latex.pdf"
    validation_path = (
        render_root / f"page-{asset.page_number:04d}" / f"{asset.id}.validation.png"
    )
    if not errors:
        try:
            source_height = max(6.0, asset.bbox[3] - asset.bbox[1])
            render_mathtext(latex, render_path, font_size=source_height * 0.78)
            render_mathtext(latex, validation_path, font_size=source_height * 0.78)
            asset.latex_visual_similarity = visual_similarity(
                Path(asset.image_path), validation_path
            )
            if asset.latex_visual_similarity < minimum_visual_similarity:
                errors.append("low_visual_similarity")
        except Exception as error:
            errors.append(f"latex_render_failed:{type(error).__name__}")
        finally:
            validation_path.unlink(missing_ok=True)

    if errors:
        render_path.unlink(missing_ok=True)
        asset.recognition_status = "review"
        asset.latex_validation_errors = errors
        return asset

    asset.recognition_status = "verified_latex"
    asset.latex_render_path = str(render_path.resolve())
    asset.latex_render_sha256 = hashlib.sha256(render_path.read_bytes()).hexdigest()
    return asset


def build_formula_contact_sheet(
    assets: list[MathAsset],
) -> tuple[bytes, list[dict[str, str]]]:
    rows: list[tuple[MathAsset, Image.Image]] = []
    metadata: list[dict[str, str]] = []
    font = ImageFont.load_default(size=22)
    for asset in assets:
        path = Path(asset.image_path)
        if not path.exists():
            continue
        with Image.open(path) as source:
            crop = source.convert("RGB")
        scale = max(2.0, min(5.0, 84.0 / max(1, crop.height)))
        resized = crop.resize(
            (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))),
            Image.Resampling.LANCZOS,
        )
        rows.append((asset, resized))
        metadata.append({
            "asset_id": asset.id,
            "ocr_hint": asset.source_text[:500],
            "detection_reason": asset.detection_reason,
        })
    if not rows:
        raise RuntimeError("No readable math crops were available for the formula contact sheet.")

    label_width = max(190, max(round(font.getlength(asset.id)) + 30 for asset, _ in rows))
    row_height = max(image.height for _, image in rows) + 24
    width = min(2600, label_width + max(image.width for _, image in rows) + 30)
    height = row_height * len(rows)
    sheet = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(sheet)
    for index, (asset, image) in enumerate(rows):
        top = index * row_height
        draw.text((12, top + 8), asset.id, fill="black", font=font)
        available_width = width - label_width - 20
        if image.width > available_width:
            image = ImageOps.contain(
                image, (available_width, row_height - 16), Image.Resampling.LANCZOS
            )
        sheet.paste(image, (label_width, top + (row_height - image.height) // 2))
        draw.line((0, top + row_height - 1, width, top + row_height - 1), fill="#cccccc")

    buffer = io.BytesIO()
    sheet.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue(), metadata
