from __future__ import annotations

from pathlib import Path
from io import BytesIO

from docx import Document
from pypdf import PdfReader, PdfWriter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from .models import BookJob
from .fonts import font_files


def _publishable(segment) -> bool:
    return bool(segment.translated_text) and segment.review_status not in {"pending", "rejected"}


def _replace_or_version(temp: Path, destination: Path) -> Path:
    candidates = [destination, destination.with_name(
        f"{destination.stem}.latest{destination.suffix}"
    )]
    candidates.extend(destination.with_name(
        f"{destination.stem}.latest-{index}{destination.suffix}"
    ) for index in range(2, 101))
    for candidate in candidates:
        try:
            temp.replace(candidate)
            return candidate
        except PermissionError:
            continue
    raise PermissionError(
        f"Could not publish {destination.name}; all 100 versioned targets are locked."
    )


def render_markdown(job: BookJob, destination: Path) -> Path:
    lines = [
        f"# {job.profile.title_guess if job.profile else 'Translated book'}",
        "",
        f"Source: `{job.source_path}`",
        f"Languages: {job.source_language} -> {job.target_language}",
        "",
    ]
    for segment in job.segments:
        if not _publishable(segment):
            continue
        lines.extend(
            [
                f"## Page {segment.page_number} · {segment.id}",
                "",
                "### Original",
                "",
                segment.source_text,
                "",
                "### Translation",
                "",
                segment.translated_text,
                "",
                f"QA: **{segment.qa_status}**",
                "",
            ]
        )
        if segment.qa_issues:
            lines.extend(["Issues:", *[f"- {issue}" for issue in segment.qa_issues], ""])
    temp = destination.with_name(f"{destination.stem}.tmp{destination.suffix}")
    temp.write_text("\n".join(lines), encoding="utf-8")
    return _replace_or_version(temp, destination)


def render_docx(job: BookJob, destination: Path) -> Path:
    document = Document()
    document.add_heading(job.profile.title_guess if job.profile else "Translated book", 0)
    for segment in job.segments:
        if not _publishable(segment):
            continue
        document.add_heading(f"Page {segment.page_number} · {segment.id}", level=1)
        document.add_heading("Original", level=2)
        document.add_paragraph(segment.source_text)
        document.add_heading("Translation", level=2)
        document.add_paragraph(segment.translated_text)
        if segment.qa_issues:
            document.add_paragraph("QA: " + "; ".join(segment.qa_issues))
    temp = destination.with_name(f"{destination.stem}.tmp{destination.suffix}")
    document.save(temp)
    return _replace_or_version(temp, destination)


def _register_vietnamese_fonts() -> tuple[str, str, str, str]:
    family = font_files()
    regular = family["regular"]
    bold = family["bold"]
    italic = family["italic"]
    bold_italic = family["bold_italic"]
    if regular.exists():
        pdfmetrics.registerFont(TTFont("BookVietnamese", str(regular)))
        pdfmetrics.registerFont(TTFont("BookVietnameseBold", str(bold if bold.exists() else regular)))
        pdfmetrics.registerFont(TTFont("BookVietnameseItalic", str(italic if italic.exists() else regular)))
        pdfmetrics.registerFont(TTFont("BookVietnameseBoldItalic", str(bold_italic if bold_italic.exists() else bold)))
        return "BookVietnamese", "BookVietnameseBold", "BookVietnameseItalic", "BookVietnameseBoldItalic"
    return "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique"


def _wrap_text(text: str, font: str, size: float, width: float) -> list[str]:
    lines: list[str] = []
    for paragraph in text.replace("\r", "").split("\n"):
        if not paragraph.strip():
            lines.append("")
            continue
        current = ""
        for word in paragraph.split():
            candidate = word if not current else f"{current} {word}"
            if pdfmetrics.stringWidth(candidate, font, size) <= width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
    return lines


def _translated_page(text: str, page_number: int, width: float, height: float) -> bytes:
    regular, bold, _, _ = _register_vietnamese_fonts()
    margin = max(36, min(width, height) * 0.075)
    body_width = width - 2 * margin
    header_space = 42
    footer_space = 24
    available = height - 2 * margin - header_space - footer_space

    font_size = 11.0
    while font_size > 7.0:
        lines = _wrap_text(text, regular, font_size, body_width)
        if len(lines) * font_size * 1.38 <= available:
            break
        font_size -= 0.5
    lines = _wrap_text(text, regular, font_size, body_width)

    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=(width, height))
    pdf.setTitle(f"Bản dịch trang {page_number}")
    pdf.setFont(bold, 13)
    pdf.drawString(margin, height - margin, f"BẢN DỊCH · TRANG PDF {page_number}")
    pdf.setStrokeColorRGB(0.72, 0.72, 0.72)
    pdf.line(margin, height - margin - 9, width - margin, height - margin - 9)

    cursor = pdf.beginText(margin, height - margin - header_space)
    cursor.setFont(regular, font_size)
    cursor.setLeading(font_size * 1.38)
    for line in lines:
        cursor.textLine(line)
    pdf.drawText(cursor)

    pdf.setFont(regular, 8)
    pdf.setFillColorRGB(0.4, 0.4, 0.4)
    pdf.drawRightString(width - margin, margin * 0.55, "Bản dịch AI · Đối chiếu với trang gốc liền trước")
    pdf.showPage()
    pdf.save()
    return output.getvalue()


def render_bilingual_pdf(job: BookJob, destination: Path) -> Path:
    """Keep source artwork and replace positioned text blocks in place."""
    source = PdfReader(job.source_path)
    writer = PdfWriter()
    translated_by_page: dict[int, list] = {}
    for segment in job.segments:
        if _publishable(segment):
            translated_by_page.setdefault(segment.page_number, []).append(segment)

    regular, bold, italic, bold_italic = _register_vietnamese_fonts()
    for page_number, original in enumerate(source.pages, start=1):
        width = float(original.mediabox.width)
        height = float(original.mediabox.height)
        blocks = [segment for segment in translated_by_page.get(page_number, [])
                  if segment.bbox and not segment.is_math]
        if blocks:
            output = BytesIO()
            overlay = canvas.Canvas(output, pagesize=(width, height))
            for segment in blocks:
                x0, top, x1, bottom = segment.bbox
                box_width, box_height = max(4.0, x1 - x0), max(4.0, bottom - top)
                r, g, b = segment.text_color
                light_text = (0.2126 * r + 0.7152 * g + 0.0722 * b) > 0.62
                overlay.saveState()
                overlay.setFillColorRGB(0, 0, 0) if light_text else overlay.setFillColorRGB(1, 1, 1)
                overlay.rect(x0 - 1.5, height - bottom - 1.5,
                             box_width + 3, box_height + 3, fill=1, stroke=0)
                overlay.restoreState()
                if segment.is_bold and segment.is_italic:
                    font = bold_italic
                elif segment.is_bold:
                    font = bold
                elif segment.is_italic:
                    font = italic
                else:
                    font = regular
                # Typography is immutable: never shrink or enlarge source font size.
                font_size = segment.font_size or 10.0
                cursor = overlay.beginText(x0, height - top - font_size)
                cursor.setFont(font, font_size)
                cursor.setLeading(font_size * 1.12)
                cursor.setFillColorRGB(r, g, b)
                lines = _wrap_text(segment.translated_text or "", font, font_size, box_width)
                for line in lines:
                    cursor.textLine(line)
                overlay.drawText(cursor)
                if segment.is_underlined:
                    overlay.setStrokeColorRGB(r, g, b)
                    overlay.setLineWidth(max(0.5, font_size / 16))
                    baseline = height - top - font_size - 1.5
                    for index, line in enumerate(lines):
                        line_width = min(box_width, pdfmetrics.stringWidth(line, font, font_size))
                        y = baseline - index * font_size * 1.12
                        overlay.line(x0, y, x0 + line_width, y)
            overlay.save()
            original.merge_page(PdfReader(BytesIO(output.getvalue())).pages[0])
        writer.add_page(original)
        # Image-only PDFs do not yet expose safe block coordinates. Keep their
        # translated companion page instead of dropping the translated content.
        unpositioned = [s.translated_text for s in translated_by_page.get(page_number, [])
                        if not s.bbox and s.translated_text]
        if unpositioned:
            companion = PdfReader(BytesIO(_translated_page(
                "\n\n".join(unpositioned), page_number, width, height)))
            writer.add_page(companion.pages[0])

    temp = destination.with_name(f"{destination.stem}.tmp{destination.suffix}")
    with temp.open("wb") as stream:
        writer.write(stream)
    return _replace_or_version(temp, destination)
