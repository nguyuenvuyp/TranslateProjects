from book_translator.document import EXTRACTOR_OCR_VERSION, _group_words_into_blocks, looks_corrupted, looks_like_math_block, segment_pages
from book_translator.models import PageText
from book_translator.hybrid import classify_math_statement


def test_segment_pages_keeps_page_and_bounds_size():
    pages = [PageText(page_number=1, text="First paragraph.\n\nSecond paragraph.")]
    segments = segment_pages(pages, max_chars=20)

    assert len(segments) == 2
    assert all(segment.page_number == 1 for segment in segments)
    assert segments[0].id == "p0001-s00001"


def test_detects_broken_pdf_font_encoding():
    broken = "/CC/C0/BX /BT/CA/CC /C7/BY /BV/C7/C5/C8/CD/CC/BX/CA"
    assert looks_corrupted(broken)
    assert not looks_corrupted("The Art of Computer Programming by Donald E. Knuth")
    assert EXTRACTOR_OCR_VERSION == "layout-ocr-v1"


def test_layout_words_become_positioned_blocks():
    words = [
        {"text": "Hello", "x0": 20, "x1": 50, "top": 30, "bottom": 40,
         "height": 10, "size": 10, "fontname": "Arial"},
        {"text": "world", "x0": 55, "x1": 90, "top": 30, "bottom": 40,
         "height": 10, "size": 10, "fontname": "Arial"},
    ]
    blocks = _group_words_into_blocks(words, 2)
    assert blocks[0].source_text == "Hello world"
    assert blocks[0].bbox == (20.0, 30.0, 90.0, 40.0)
    assert blocks[0].id == "p0002-b0001"


def test_math_font_block_is_protected_from_translation():
    words = [{"text": "x", "x0": 20, "x1": 25, "top": 30, "bottom": 40,
              "height": 10, "size": 10, "fontname": "ABCDEF+CMMI10",
              "non_stroking_color": (0, 0, 0)},
             {"text": "=", "x0": 27, "x1": 32, "top": 30, "bottom": 40,
              "height": 10, "size": 10, "fontname": "ABCDEF+CMSY10",
              "non_stroking_color": (0, 0, 0)}]
    assert _group_words_into_blocks(words, 1)[0].is_math


def test_prose_with_one_equals_sign_is_not_misclassified_as_math():
    assert not looks_like_math_block("1 min charge = 3h of use", "Arial")


def test_italic_and_underline_styles_are_recorded():
    words = [{"text": "Styled", "x0": 20, "x1": 55, "top": 30, "bottom": 40,
              "height": 10, "size": 10, "fontname": "Arial-Italic",
              "non_stroking_color": (0, 0, 0), "underlined": True}]
    block = _group_words_into_blocks(words, 1)[0]
    assert block.is_italic
    assert block.is_underlined


def test_hybrid_math_policy_protects_algorithm_and_formula_but_not_normal_prose():
    assert classify_math_statement("L3. [Find j.] Set j ← 1 and cj + 1 = cj+1.") == "algorithm_statement"
    assert classify_math_statement("x′ ← y′ and t′ ← t′ + 1") in {"assignment", "operator_dense"}
    assert classify_math_statement("The case m = 2 was discovered by Abraham Lempel.") is None
