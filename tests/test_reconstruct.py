from pathlib import Path
import hashlib

import pymupdf
from PIL import Image, ImageDraw

from book_translator.models import BookJob, MathAsset, Segment
from book_translator.formula import apply_formula_recognition
from book_translator.models import FormulaRecognition
from book_translator.reconstruct import reconstruct_pdf


def test_reconstruction_removes_source_text_and_passes_render_gate(tmp_path: Path):
    source = tmp_path / "source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=300, height=200)
    page.draw_rect((10, 10, 290, 190), color=(0.2, 0.4, 0.8), width=2)
    page.insert_text((30, 70), "Original sentence", fontsize=12)
    document.save(source)
    document.close()

    job = BookJob(
        source_path=str(source),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="scene-text-v1",
        segments=[Segment(
            id="p0001-f0001",
            page_number=1,
            source_text="Original sentence",
            translated_text="Cau da duoc dich",
            bbox=(30, 56, 140, 74),
            font_size=12,
            qa_status="pass",
        )],
    )
    destination = tmp_path / "translated.pdf"
    report_path = tmp_path / "render-report.json"

    actual, report = reconstruct_pdf(job, destination, report_path)

    output = pymupdf.open(actual)
    extracted = output[0].get_text()
    output.close()
    assert "Original sentence" not in extracted
    assert report["final_ready"] is True
    assert report["violation_count"] == 0
    assert report["pages"][0]["background_comparison"]["outside_text_changed_ratio"] == 0


def test_reconstruction_replaces_math_text_with_hashed_source_crop(tmp_path: Path):
    source = tmp_path / "math-source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=300, height=160)
    page.insert_text((30, 55), "Ordinary prose", fontsize=11)
    page.insert_text((30, 100), "x = y + 1", fontsize=13)
    document.save(source)
    document.close()

    crop = tmp_path / "formula.png"
    image = Image.new("RGB", (260, 32), "white")
    ImageDraw.Draw(image).text((2, 2), "x = y + 1", fill="black")
    image.save(crop)
    digest = hashlib.sha256(crop.read_bytes()).hexdigest()
    job = BookJob(
        source_path=str(source), source_language="English", target_language="Vietnamese",
        total_pages=1, extracted_pages=1, extractor_version="hybrid-ocr-math-image-v1",
        segments=[Segment(
            id="p0001-h0001", page_number=1, source_text="Ordinary prose",
            translated_text="Van ban", bbox=(28, 42, 120, 58), font_size=11,
            qa_status="pass",
        )],
        math_assets=[MathAsset(
            id="p0001-m0001", page_number=1, bbox=(28, 84, 120, 104),
            image_path=str(crop), sha256=digest, source_text="x = y + 1",
        )],
    )
    _, report = reconstruct_pdf(job, tmp_path / "math-output.pdf", tmp_path / "report.json")

    assert report["final_ready"] is True
    assert report["pages"][0]["math_assets_expected"] == 1
    assert report["pages"][0]["math_assets_placed"] == 1


def test_reconstruction_uses_verified_latex_render(tmp_path: Path):
    source = tmp_path / "latex-source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=300, height=160)
    page.insert_text((30, 100), "x^2 + y_1 = 10", fontsize=13)
    document.save(source)
    document.close()

    crop = tmp_path / "latex-evidence.png"
    image = Image.new("RGB", (260, 40), "white")
    ImageDraw.Draw(image).text((2, 2), "x^2 + y_1 = 10", fill="black")
    image.save(crop)
    asset = MathAsset(
        id="p0001-m0001",
        page_number=1,
        bbox=(28, 84, 160, 106),
        image_path=str(crop),
        sha256=hashlib.sha256(crop.read_bytes()).hexdigest(),
        source_text="x^2 + y_1 = 10",
        recognition_status="pending",
    )
    apply_formula_recognition(
        asset,
        FormulaRecognition(
            asset_id=asset.id,
            kind="formula",
            latex=r"x^2 + y_1 = 10",
            confidence=0.99,
        ),
        tmp_path / "latex-renders",
        minimum_visual_similarity=0.0,
    )
    assert asset.recognition_status == "verified_latex"
    job = BookJob(
        source_path=str(source),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="hybrid-ocr-math-latex-v6",
        segments=[],
        math_assets=[asset],
    )

    _, report = reconstruct_pdf(
        job, tmp_path / "latex-output.pdf", tmp_path / "latex-report.json"
    )

    assert report["pages"][0]["math_latex_placed"] == 1
    assert report["pages"][0]["math_source_fallback"] == 0
    assert report["pages"][0]["math_asset_comparisons"][0]["render_mode"] == "verified_latex"


def test_reconstruction_renders_translated_mixed_prose_and_latex(tmp_path: Path):
    source = tmp_path / "mixed-source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=400, height=160)
    page.insert_text((30, 90), "If x != y, continue.", fontsize=11)
    document.save(source)
    document.close()

    evidence = tmp_path / "mixed-evidence.png"
    image = Image.new("RGB", (500, 40), "white")
    ImageDraw.Draw(image).text((2, 2), "If x != y, continue.", fill="black")
    image.save(evidence)
    source_text = r"If $x \ne y$, continue."
    translated = r"Nếu $x \ne y$, tiếp tục."
    job = BookJob(
        source_path=str(source),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="hybrid-ocr-math-latex-v6",
        segments=[
            Segment(
                id="p0001-f0001",
                page_number=1,
                source_text=source_text,
                translated_text=translated,
                bbox=(28, 74, 220, 96),
                font_size=11,
                contains_inline_latex=True,
                source_asset_path=str(evidence),
                source_asset_sha256=hashlib.sha256(evidence.read_bytes()).hexdigest(),
                qa_status="pass",
            )
        ],
    )

    _, report = reconstruct_pdf(
        job, tmp_path / "mixed-output.pdf", tmp_path / "mixed-report.json"
    )

    mixed = report["pages"][0]["mixed_math_segments"]
    assert len(mixed) == 1
    assert mixed[0]["render_mode"] == "mixed_latex"


def test_reconstruction_falls_back_instead_of_placing_overflowing_mixed_latex(
    tmp_path: Path,
):
    source = tmp_path / "mixed-overflow-source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=300, height=160)
    page.insert_text((30, 90), "If x != y, continue.", fontsize=11)
    document.save(source)
    document.close()

    evidence = tmp_path / "mixed-overflow-evidence.png"
    image = Image.new("RGB", (500, 40), "white")
    ImageDraw.Draw(image).text((2, 2), "If x != y, continue.", fill="black")
    image.save(evidence)
    job = BookJob(
        source_path=str(source),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="hybrid-ocr-math-latex-v7",
        segments=[
            Segment(
                id="p0001-f0001",
                page_number=1,
                source_text=r"If $x \ne y$, continue.",
                translated_text=(
                    r"DayLaMotTokenRatDaiKhongTheXuongDongVaKhongTheVuaKhung "
                    r"$x \ne y$."
                ),
                bbox=(28, 74, 120, 96),
                font_size=11,
                contains_inline_latex=True,
                source_asset_path=str(evidence),
                source_asset_sha256=hashlib.sha256(evidence.read_bytes()).hexdigest(),
                qa_status="pass",
            )
        ],
    )

    _, report = reconstruct_pdf(
        job,
        tmp_path / "mixed-overflow-output.pdf",
        tmp_path / "mixed-overflow-report.json",
    )

    mixed = report["pages"][0]["mixed_math_segments"][0]
    assert mixed["render_mode"] == "mixed_source_fallback_overflow"
    assert mixed["target_bbox"] == mixed["source_bbox"]
    assert any(
        item["type"] == "mixed_math_width_overflow"
        for item in report["pages"][0]["violations"]
    )


def test_reconstruction_wraps_mixed_latex_at_natural_font_size(tmp_path: Path):
    source = tmp_path / "mixed-wrap-source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=400, height=200)
    page.insert_text((30, 90), "If x != y, continue.", fontsize=9)
    document.save(source)
    document.close()

    evidence = tmp_path / "mixed-wrap-evidence.png"
    image = Image.new("RGB", (500, 80), "white")
    ImageDraw.Draw(image).text((2, 2), "If x != y, continue.", fill="black")
    image.save(evidence)
    job = BookJob(
        source_path=str(source),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="hybrid-ocr-math-latex-v7",
        segments=[
            Segment(
                id="p0001-f0001",
                page_number=1,
                source_text=r"If $x \ne y$, continue with the next item.",
                translated_text=(
                    r"Neu $x \ne y$, hay tiep tuc voi phan tu ke tiep "
                    r"trong day dang xet."
                ),
                bbox=(28, 70, 200, 105),
                font_size=9,
                contains_inline_latex=True,
                source_asset_path=str(evidence),
                source_asset_sha256=hashlib.sha256(evidence.read_bytes()).hexdigest(),
                qa_status="pass",
            )
        ],
    )

    _, report = reconstruct_pdf(
        job,
        tmp_path / "mixed-wrap-output.pdf",
        tmp_path / "mixed-wrap-report.json",
    )

    mixed = report["pages"][0]["mixed_math_segments"][0]
    assert mixed["render_mode"] == "mixed_latex_wrapped"
    assert not any(
        item["type"].startswith("mixed_math_")
        for item in report["pages"][0]["violations"]
    )
