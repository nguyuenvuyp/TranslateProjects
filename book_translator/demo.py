from __future__ import annotations

import re
from pathlib import Path

from reportlab.pdfgen import canvas

from .models import (
    BookProfile, GlossaryEntry, GlossaryResult, PageTranscription,
    QAResult, TranslationResult,
)


class DemoLLMClient:
    """Deterministic offline provider used to demonstrate the harness itself."""

    def __init__(self, fail_first_translation: bool = True):
        self.fail_first_translation = fail_first_translation
        self._failed = False

    @staticmethod
    def _segment_id(prompt: str) -> str:
        match = re.search(r"(?:SEGMENT ID:\s*|segment\s+)([\w-]+)", prompt, re.I)
        return match.group(1) if match else "demo-segment"

    def generate_structured(self, *, prompt: str, schema, **kwargs):
        if schema is BookProfile:
            return BookProfile(
                title_guess="Harness Engineering Demo", source_language="English",
                domain="software engineering", audience="technical readers",
                tone="clear and practical", summary="An offline harness demonstration.",
                style_rules=["Natural Vietnamese", "Preserve technical terms"],
                preserve_terms=["AI", "API", "URL"],
            )
        if schema is GlossaryResult:
            return GlossaryResult(entries=[
                GlossaryEntry(source="harness", translation="hệ thống điều phối", note="AI context"),
            ])
        if schema is TranslationResult:
            segment_id = self._segment_id(prompt)
            if "SOURCE SEGMENT:" in prompt:
                if self.fail_first_translation and not self._failed:
                    self._failed = True
                    raise TimeoutError("temporary demo timeout")
                source = prompt.split("SOURCE SEGMENT:", 1)[1].strip()
                translated = "[DEMO VI] " + source
            else:
                draft = prompt.split("DRAFT:", 1)[-1].strip()
                translated = draft.replace("[DEMO VI]", "[DEMO VI · EDITED]", 1)
            return TranslationResult(segment_id=segment_id, translated_text=translated)
        if schema is QAResult:
            return QAResult(status="pass")
        raise TypeError(f"Demo provider does not support schema {schema.__name__}")

    def generate_image_structured(self, *, prompt: str, schema, **kwargs):
        if schema is PageTranscription:
            return PageTranscription(page_number=1, full_text="Offline demo page")
        raise TypeError(f"Demo provider does not support schema {schema.__name__}")


def create_demo_pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path), pagesize=(595, 842))
    pdf.setTitle("Harness Engineering Demo")
    pdf.setFont("Helvetica-Bold", 22)
    pdf.drawString(54, 770, "Harness Engineering Demo")
    pdf.setFont("Helvetica", 12)
    pdf.drawString(54, 720, "A reliable agent uses tools, memory, verification, and budgets.")
    pdf.drawString(54, 695, "Keep URL https://example.com and number 2026 unchanged.")
    pdf.save()
    return path
