from __future__ import annotations

import json
import re
from collections import Counter
from typing import Protocol

from .models import (
    BookProfile,
    FormulaRecognitionBatch,
    GlossaryEntry,
    GlossaryResult,
    QAResult,
    PageTranscription,
    Segment,
    TranslationResult,
)
from .prompt_registry import load_prompt
from .formula import inline_latex_spans


class StructuredLLM(Protocol):
    def generate_structured(self, **kwargs): ...
    def generate_image_structured(self, **kwargs): ...


class VisionTranscriberAgent:
    PROMPT_VERSION = "vision-transcriber-v2"
    _PROMPT = load_prompt(PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content
    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    def run(self, page_number: int, image_bytes: bytes, local_ocr_text: str) -> str:
        result = self.llm.generate_image_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(
                f"Transcribe this image. Its internal PDF index is {page_number}; this is metadata, "
                "not necessarily the page number printed in the image. Preserve paragraph breaks and hyphenated "
                f"technical notation.\n\nLOCAL OCR HINT (may be wrong or incomplete):\n{local_ocr_text}"
            ),
            image_bytes=image_bytes,
            schema=PageTranscription,
        )
        # The model can report the page number printed on the sheet instead of the
        # PDF's internal index. The caller owns ordering, so this field is advisory.
        if not result.full_text.strip():
            raise RuntimeError(f"Vision returned no transcription for page {page_number}.")
        maximum_reasonable_length = max(4000, len(local_ocr_text) * 2 + 1000)
        if len(result.full_text) > maximum_reasonable_length:
            raise RuntimeError(
                f"Vision returned runaway output for page {page_number}: "
                f"{len(result.full_text)} characters for {len(local_ocr_text)} OCR characters."
            )
        return result.full_text.strip()


class FormulaTranscriberAgent:
    PROMPT_VERSION = "formula-transcriber-v1"
    _PROMPT = load_prompt(PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content

    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    def run(
        self,
        page_number: int,
        image_bytes: bytes,
        asset_metadata: list[dict[str, str]],
    ) -> FormulaRecognitionBatch:
        expected_ids = [item["asset_id"] for item in asset_metadata]
        result = self.llm.generate_image_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(
                f"Transcribe the labeled candidates from internal PDF page {page_number}. "
                "Return exactly one item for every asset ID and no additional IDs.\n\n"
                f"ASSET METADATA:\n{json.dumps(asset_metadata, ensure_ascii=False)}"
            ),
            image_bytes=image_bytes,
            schema=FormulaRecognitionBatch,
        )
        returned_ids = [item.asset_id for item in result.items]
        if result.page_number != page_number:
            raise RuntimeError(
                f"Formula transcriber returned page {result.page_number}, expected {page_number}."
            )
        if len(returned_ids) != len(set(returned_ids)):
            raise RuntimeError("Formula transcriber returned duplicate asset IDs.")
        if set(returned_ids) != set(expected_ids):
            missing = sorted(set(expected_ids) - set(returned_ids))
            unexpected = sorted(set(returned_ids) - set(expected_ids))
            raise RuntimeError(
                f"Formula transcriber asset mismatch; missing={missing}, unexpected={unexpected}."
            )
        for item in result.items:
            if item.kind == "formula" and not (item.latex or "").strip():
                raise RuntimeError(
                    f"Formula transcriber returned empty LaTeX for {item.asset_id}."
                )
        return result


class BookAnalyzerAgent:
    PROMPT_VERSION = "book-analyzer-v1"
    _PROMPT = load_prompt(PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content
    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    def run(self, sample: str, source_language: str, target_language: str) -> BookProfile:
        lang_instruction = (
            f"Detect the source language of this book sample and analyze it for translation into {target_language}."
            if source_language.lower() in {"auto", "detect"}
            else f"Analyze this {source_language} book for translation into {target_language}."
        )
        return self.llm.generate_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(
                f"{lang_instruction}\n\n"
                f"BOOK SAMPLE:\n{sample}"
            ),
            schema=BookProfile,
        )


class GlossaryAgent:
    PROMPT_VERSION = "glossary-v1"
    _PROMPT = load_prompt(PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content
    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    def run(
        self, sample: str, profile: BookProfile, target_language: str
    ) -> list[GlossaryEntry]:
        result = self.llm.generate_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(
                f"Create a glossary for translation into {target_language}.\n"
                f"BOOK PROFILE:\n{profile.model_dump_json()}\n\nBOOK SAMPLE:\n{sample}"
            ),
            schema=GlossaryResult,
        )
        return result.entries


class TranslatorAgent:
    PROMPT_VERSION = "translator-layout-v1"
    _PROMPT = load_prompt(PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content
    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    def run(
        self,
        segment: Segment,
        profile: BookProfile,
        glossary: list[GlossaryEntry],
        previous_translation: str,
        target_language: str,
    ) -> TranslationResult:
        memory = {
            "profile": profile.model_dump(),
            "glossary": [entry.model_dump() for entry in glossary],
            "previous_translation_tail": previous_translation[-1200:],
        }
        original_lines = max(1, round(
            ((segment.bbox[3] - segment.bbox[1]) / ((segment.font_size or 10) * 1.15))
        )) if segment.bbox else max(1, segment.source_text.count("\n") + 1)
        layout_constraints = {
            "font_size_is_immutable": True,
            "target_line_budget": original_lines,
            "target_character_budget": max(20, round(len(segment.source_text) * 1.15)),
            "instruction": "Be concise within this budget when possible, but never omit meaning or facts.",
        }
        return self.llm.generate_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(
                f"Translate segment {segment.id} into {target_language}.\n"
                f"BOOK MEMORY:\n{json.dumps(memory, ensure_ascii=False)}\n\n"
                f"LAYOUT CONTRACT:\n{json.dumps(layout_constraints, ensure_ascii=False)}\n\n"
                f"SOURCE SEGMENT:\n{segment.source_text}"
            ),
            schema=TranslationResult,
            temperature=0.15,
        )


class LanguageEditorAgent:
    PROMPT_VERSION = "language-editor-layout-v1"
    FIT_PROMPT_VERSION = "layout-fit-v1"
    _PROMPT = load_prompt(PROMPT_VERSION)
    _FIT_PROMPT = load_prompt(FIT_PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    FIT_PROMPT_HASH = _FIT_PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content
    FIT_SYSTEM_INSTRUCTION = _FIT_PROMPT.content
    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    def run(self, segment: Segment, draft: str, profile: BookProfile,
            glossary: list[GlossaryEntry], target_language: str) -> TranslationResult:
        original_lines = max(1, round(
            ((segment.bbox[3] - segment.bbox[1]) / ((segment.font_size or 10) * 1.15))
        )) if segment.bbox else max(1, segment.source_text.count("\n") + 1)
        return self.llm.generate_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(f"SEGMENT ID: {segment.id}\nTARGET: {target_language}\n"
                    f"STYLE: {json.dumps(profile.style_rules, ensure_ascii=False)}\n"
                    f"GLOSSARY: {json.dumps([g.model_dump() for g in glossary], ensure_ascii=False)}\n\n"
                    f"LAYOUT: keep the edited result concise, ideally within {original_lines} lines and "
                    f"about {max(20, round(len(segment.source_text) * 1.15))} characters; never omit facts.\n\n"
                    f"SOURCE:\n{segment.source_text}\n\nDRAFT:\n{draft}"),
            schema=TranslationResult, temperature=0.1,
        )

    def fit(self, segment: Segment, draft: str, target_language: str,
            max_lines: int, max_characters: int) -> TranslationResult:
        return self.llm.generate_structured(
            system_instruction=self.FIT_SYSTEM_INSTRUCTION,
            prompt=(
                f"SEGMENT ID: {segment.id}\nTARGET: {target_language}\n"
                f"HARD LIMIT: at most {max_lines} lines and approximately {max_characters} characters.\n\n"
                f"SOURCE:\n{segment.source_text}\n\nCURRENT DRAFT:\n{draft}"
            ),
            schema=TranslationResult,
            temperature=0.0,
        )


class QAAgent:
    PROMPT_VERSION = "translation-qa-v1"
    _PROMPT = load_prompt(PROMPT_VERSION)
    PROMPT_HASH = _PROMPT.sha256
    SYSTEM_INSTRUCTION = _PROMPT.content
    DETERMINISTIC_ISSUE_MESSAGES = {
        "Source text is corrupted PDF font data; OCR is required.",
        "Numbers or numeric tokens differ from the source.",
        "URLs differ from the source.",
        "Inline LaTeX spans differ from the source.",
    }
    def __init__(self, llm: StructuredLLM):
        self.llm = llm

    @staticmethod
    def _numeric_tokens(text: str) -> Counter[str]:
        # A separator belongs to a number only when another digit follows it.
        # This avoids treating the hyphen in "1-minute" as numeric data while
        # retaining values such as 24/7 and 10-12. Vietnamese commonly swaps
        # decimal / thousands dots and commas, so those glyphs are canonicalized.
        tokens = re.findall(
            r"(?<!\w)\d+(?:[.,]\d+)*(?:[:/%-]\d+(?:[.,]\d+)*)*",
            text,
        )
        return Counter(token.replace(",", ".") for token in tokens)

    @staticmethod
    def deterministic_issues(source: str, translation: str) -> list[str]:
        issues: list[str] = []
        if re.search(r"(?:/[A-Z0-9]{2}){5,}|(?:\(cid:\d+\)\s*){5,}", source):
            issues.append("Source text is corrupted PDF font data; OCR is required.")
        source_numbers = QAAgent._numeric_tokens(source)
        target_numbers = QAAgent._numeric_tokens(translation)

        # Vietnamese normally renders an English month name as "tháng N".
        # Remove that legitimate extra numeric token before comparison.
        month_numbers = {
            "january": "1", "february": "2", "march": "3", "april": "4",
            "may": "5", "june": "6", "july": "7", "august": "8",
            "september": "9", "october": "10", "november": "11", "december": "12",
        }
        source_lower = source.lower()
        for month, number in month_numbers.items():
            occurrences = len(re.findall(rf"\b{month}\b", source_lower))
            removable = min(
                occurrences,
                max(0, target_numbers[number] - source_numbers[number]),
            )
            target_numbers[number] -= removable
            if target_numbers[number] == 0:
                del target_numbers[number]
        if source_numbers != target_numbers:
            issues.append("Numbers or numeric tokens differ from the source.")

        source_urls = re.findall(r"https?://\S+|www\.\S+", source)
        target_urls = re.findall(r"https?://\S+|www\.\S+", translation)
        if source_urls != target_urls:
            issues.append("URLs differ from the source.")
        if inline_latex_spans(source) != inline_latex_spans(translation):
            issues.append("Inline LaTeX spans differ from the source.")
        return issues

    def run(
        self,
        segment: Segment,
        translated_text: str,
        glossary: list[GlossaryEntry],
        target_language: str,
    ) -> QAResult:
        result = self.llm.generate_structured(
            system_instruction=self.SYSTEM_INSTRUCTION,
            prompt=(
                f"TARGET LANGUAGE: {target_language}\n"
                f"GLOSSARY: {json.dumps([g.model_dump() for g in glossary], ensure_ascii=False)}\n\n"
                f"SOURCE:\n{segment.source_text}\n\nTRANSLATION:\n{translated_text}"
            ),
            schema=QAResult,
            temperature=0.0,
        )
        deterministic = self.deterministic_issues(segment.source_text, translated_text)
        if deterministic:
            result.status = "review"
            result.issues = list(dict.fromkeys(result.issues + deterministic))
        return result
