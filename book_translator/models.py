from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class PageText(BaseModel):
    page_number: int
    text: str


class PageTranscription(BaseModel):
    page_number: int
    full_text: str
    uncertain_fragments: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class FormulaRecognition(BaseModel):
    asset_id: str
    kind: Literal["formula", "mixed", "prose", "page_number", "uncertain"]
    latex: str | None = None
    normalized_source: str = ""
    confidence: float = Field(ge=0.0, le=1.0)
    notes: list[str] = Field(default_factory=list)


class FormulaRecognitionBatch(BaseModel):
    page_number: int
    items: list[FormulaRecognition]


class Segment(BaseModel):
    id: str
    page_number: int
    source_text: str
    translated_text: str | None = None
    translation_notes: list[str] = Field(default_factory=list)
    uncertain_terms: list[str] = Field(default_factory=list)
    source_issues: list[str] = Field(default_factory=list)
    qa_status: Literal["pending", "pass", "review"] = "pending"
    qa_issues: list[str] = Field(default_factory=list)
    # PDF coordinates in points, using a top-left origin: x0, top, x1, bottom.
    bbox: tuple[float, float, float, float] | None = None
    font_size: float | None = None
    font_name: str | None = None
    is_bold: bool = False
    is_italic: bool = False
    is_underlined: bool = False
    is_math: bool = False
    contains_inline_latex: bool = False
    source_asset_path: str | None = None
    source_asset_sha256: str | None = None
    text_color: tuple[float, float, float] = (0.0, 0.0, 0.0)
    review_status: Literal["not_required", "pending", "approved", "rejected"] = "not_required"
    prompt_versions: dict[str, str] = Field(default_factory=dict)


class MathAsset(BaseModel):
    """Source evidence plus an optional validated LaTeX reconstruction."""
    id: str
    page_number: int
    bbox: tuple[float, float, float, float]
    image_path: str
    sha256: str
    source_text: str = ""
    detection_reason: str = "math_statement"
    content_kind: Literal[
        "formula", "mixed", "prose", "page_number", "uncertain"
    ] = "uncertain"
    recognition_status: Literal[
        "pending", "verified_latex", "source_fallback", "review"
    ] = "source_fallback"
    latex: str | None = None
    latex_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    latex_render_path: str | None = None
    latex_render_sha256: str | None = None
    latex_visual_similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    latex_validation_errors: list[str] = Field(default_factory=list)
    recognition_notes: list[str] = Field(default_factory=list)
    prompt_version: str | None = None


class BookProfile(BaseModel):
    title_guess: str
    source_language: str
    domain: str
    audience: str
    tone: str
    summary: str
    style_rules: list[str]
    preserve_terms: list[str]


class GlossaryEntry(BaseModel):
    source: str
    translation: str
    note: str = ""


class GlossaryResult(BaseModel):
    entries: list[GlossaryEntry]


class TranslationResult(BaseModel):
    segment_id: str
    translated_text: str
    uncertain_terms: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class QAResult(BaseModel):
    status: Literal["pass", "review"]
    issues: list[str] = Field(default_factory=list)
    suggested_translation: str | None = None


class BookJob(BaseModel):
    source_path: str
    source_language: str
    target_language: str
    total_pages: int = 0
    extracted_pages: int = 0
    extractor_version: str = "text-v1"
    profile: BookProfile | None = None
    glossary: list[GlossaryEntry] = Field(default_factory=list)
    segments: list[Segment]
    math_assets: list[MathAsset] = Field(default_factory=list)
