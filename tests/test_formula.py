from __future__ import annotations

import hashlib
from pathlib import Path

from PIL import Image, ImageDraw

from book_translator.config import Settings
from book_translator.formula import (
    apply_formula_recognition,
    build_formula_contact_sheet,
    inline_latex_spans,
    render_mixed_mathtext_bytes,
    render_mathtext,
    validate_mixed_mathtext,
)
from book_translator.harness import HarnessPolicy, HarnessRuntime, JsonlTracer
from book_translator.models import (
    BookJob,
    FormulaRecognition,
    FormulaRecognitionBatch,
    MathAsset,
)
from book_translator.pipeline import TranslationPipeline
from book_translator.pipeline import _source_pdf_font_size
from book_translator.pipeline import _is_recovered_segment_duplicate
from book_translator.models import Segment


def _asset(tmp_path: Path, *, status: str = "pending") -> MathAsset:
    source = tmp_path / "formula-source.png"
    render_mathtext(r"x^2 + y_1 = 10", source, font_size=12)
    return MathAsset(
        id="p0001-m0001",
        page_number=1,
        bbox=(30, 50, 180, 72),
        image_path=str(source),
        sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        source_text="x² + y₁ = 10",
        recognition_status=status,
    )


def test_valid_latex_is_rendered_and_hashed(tmp_path: Path):
    asset = _asset(tmp_path)
    recognition = FormulaRecognition(
        asset_id=asset.id,
        kind="formula",
        latex=r"x^2 + y_1 = 10",
        normalized_source="x² + y₁ = 10",
        confidence=0.99,
    )

    apply_formula_recognition(asset, recognition, tmp_path / "rendered")

    assert asset.recognition_status == "verified_latex"
    assert asset.latex == r"x^2 + y_1 = 10"
    assert Path(asset.latex_render_path or "").exists()
    assert asset.latex_render_sha256
    assert asset.latex_visual_similarity and asset.latex_visual_similarity > 0.08
    assert not asset.latex_validation_errors


def test_unsafe_or_unbalanced_latex_is_review_gated(tmp_path: Path):
    asset = _asset(tmp_path)
    recognition = FormulaRecognition(
        asset_id=asset.id,
        kind="formula",
        latex=r"\input{secrets",
        confidence=0.99,
    )

    apply_formula_recognition(asset, recognition, tmp_path / "rendered")

    assert asset.recognition_status == "review"
    assert "forbidden_latex_command" in asset.latex_validation_errors
    assert "unbalanced_braces" in asset.latex_validation_errors
    assert asset.latex_render_path is None


def test_contact_sheet_keeps_exact_asset_ids(tmp_path: Path):
    first = _asset(tmp_path)
    second_path = tmp_path / "second.png"
    image = Image.new("RGB", (100, 30), "white")
    ImageDraw.Draw(image).text((4, 4), "n + 1", fill="black")
    image.save(second_path)
    second = MathAsset(
        id="p0001-m0002",
        page_number=1,
        bbox=(30, 80, 130, 100),
        image_path=str(second_path),
        sha256=hashlib.sha256(second_path.read_bytes()).hexdigest(),
        source_text="n + 1",
        recognition_status="pending",
    )

    image_bytes, metadata = build_formula_contact_sheet([first, second])

    assert image_bytes.startswith(b"\x89PNG")
    assert [item["asset_id"] for item in metadata] == [first.id, second.id]


def test_mixed_prose_and_latex_can_be_rendered_without_tex_installation():
    source = r"If $x^\prime \ne y^\prime$, set $x^\prime \leftarrow y^\prime$."
    translated = r"Nếu $x^\prime \ne y^\prime$, đặt $x^\prime \leftarrow y^\prime$."

    assert not validate_mixed_mathtext(translated)
    assert inline_latex_spans(source) == inline_latex_spans(translated)
    image_bytes, size = render_mixed_mathtext_bytes(translated, font_size=11)
    assert image_bytes.startswith(b"%PDF")
    assert size[0] > size[1] > 0


def test_mixed_row_font_size_comes_from_source_pdf_span(tmp_path: Path):
    import pymupdf

    source = tmp_path / "font-source.pdf"
    document = pymupdf.open()
    page = document.new_page(width=400, height=200)
    page.insert_text((30, 90), "A long mixed formula row", fontsize=8.5)
    document.save(source)
    document.close()

    size = _source_pdf_font_size(str(source), 1, (28, 72, 360, 102))

    assert size == 8.5


def test_recovered_mixed_row_detects_contained_ocr_duplicate():
    existing = Segment(
        id="p0001-h0001",
        page_number=1,
        source_text="denotes the sequence Gamma in reverse order with 1 prefixed",
        bbox=(200, 100, 460, 113),
    )
    recovered = (
        "each string, and $1\\Gamma_n^R$ denotes the sequence $\\Gamma_n$ "
        "in reverse order with 1 prefixed to each string"
    )

    assert _is_recovered_segment_duplicate(
        existing, (110, 98, 470, 126), recovered
    )


class _ProseClassifier:
    def generate_image_structured(self, *, schema, **kwargs):
        assert schema is FormulaRecognitionBatch
        return FormulaRecognitionBatch(
            page_number=1,
            items=[
                FormulaRecognition(
                    asset_id="p0001-m0001",
                    kind="prose",
                    normalized_source="This sentence must be translated.",
                    confidence=0.98,
                )
            ],
        )


def test_detector_false_positive_returns_to_translation_queue(tmp_path: Path):
    asset = _asset(tmp_path)
    job = BookJob(
        source_path=str(tmp_path / "book.pdf"),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="hybrid-ocr-math-latex-v6",
        segments=[],
        math_assets=[asset],
    )
    state_path = tmp_path / ".work" / "book" / "state.json"
    runtime = HarnessRuntime(
        JsonlTracer(tmp_path / "events.jsonl"),
        HarnessPolicy(max_retries=0, retry_base_seconds=0),
    )
    settings = Settings(
        api_key="",
        model="test",
        source_language="English",
        target_language="Vietnamese",
        max_segment_chars=4500,
    )
    pipeline = TranslationPipeline(
        settings, tmp_path, llm=_ProseClassifier(), runtime=runtime
    )
    pipeline._active_job_dir = state_path.parent

    pipeline._recognize_formulas(job, state_path)

    assert not job.math_assets
    assert len(job.segments) == 1
    assert job.segments[0].source_text == "This sentence must be translated."
    assert job.segments[0].translated_text is None
    assert state_path.exists()


class _MixedClassifier:
    def generate_image_structured(self, *, schema, **kwargs):
        assert schema is FormulaRecognitionBatch
        return FormulaRecognitionBatch(
            page_number=1,
            items=[
                FormulaRecognition(
                    asset_id="p0001-m0001",
                    kind="mixed",
                    normalized_source=(
                        r"If $x^\prime \ne y^\prime$, "
                        r"set $x^\prime \leftarrow y^\prime$."
                    ),
                    confidence=0.98,
                )
            ],
        )


def test_mixed_row_returns_to_translation_with_immutable_latex(tmp_path: Path):
    asset = _asset(tmp_path)
    job = BookJob(
        source_path=str(tmp_path / "book.pdf"),
        source_language="English",
        target_language="Vietnamese",
        total_pages=1,
        extracted_pages=1,
        extractor_version="hybrid-ocr-math-latex-v6",
        segments=[],
        math_assets=[asset],
    )
    state_path = tmp_path / ".work" / "book" / "state.json"
    runtime = HarnessRuntime(
        JsonlTracer(tmp_path / "events.jsonl"),
        HarnessPolicy(max_retries=0, retry_base_seconds=0),
    )
    pipeline = TranslationPipeline(
        Settings(
            api_key="",
            model="test",
            source_language="English",
            target_language="Vietnamese",
            max_segment_chars=4500,
        ),
        tmp_path,
        llm=_MixedClassifier(),
        runtime=runtime,
    )
    pipeline._active_job_dir = state_path.parent

    pipeline._recognize_formulas(job, state_path)

    assert not job.math_assets
    assert len(job.segments) == 1
    assert job.segments[0].contains_inline_latex is True
    assert len(inline_latex_spans(job.segments[0].source_text)) == 2
    assert job.segments[0].source_asset_sha256 == asset.sha256
