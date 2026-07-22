from __future__ import annotations

import json
from pathlib import Path

import pymupdf
import pytest

from book_translator.cli import (
    _isolated_translation_source,
    _print_translation_outcome,
)


def source_pdf(path: Path, pages: int = 5) -> Path:
    document = pymupdf.open()
    try:
        for page_number in range(1, pages + 1):
            page = document.new_page()
            page.insert_text((72, 72), f"Source page {page_number}")
        document.save(path)
    finally:
        document.close()
    return path


def test_max_pages_builds_an_isolated_first_pages_input(tmp_path: Path):
    source = source_pdf(tmp_path / "book.pdf")

    isolated = _isolated_translation_source(
        tmp_path, source, pages=None, max_pages=3
    )

    assert isolated != source
    assert isolated.name == "book.pages-0001-0002-0003.pdf"
    with pymupdf.open(isolated) as document:
        assert len(document) == 3
        assert "Source page 1" in document[0].get_text()
        assert "Source page 3" in document[2].get_text()


def test_large_max_pages_uses_short_range_label(tmp_path: Path):
    source = source_pdf(tmp_path / "book.pdf", pages=25)

    isolated = _isolated_translation_source(
        tmp_path, source, pages=None, max_pages=20
    )

    assert isolated.name == "book.pages-0001-to-0020.pdf"
    with pymupdf.open(isolated) as document:
        assert len(document) == 20



def test_sparse_pages_are_isolated_and_conflicting_scope_is_rejected(tmp_path: Path):
    source = source_pdf(tmp_path / "book.pdf")

    isolated = _isolated_translation_source(
        tmp_path, source, pages=[2, 5], max_pages=None
    )

    with pymupdf.open(isolated) as document:
        assert len(document) == 2
        assert "Source page 2" in document[0].get_text()
        assert "Source page 5" in document[1].get_text()
    with pytest.raises(SystemExit, match="either --pages or --max-pages"):
        _isolated_translation_source(
            tmp_path, source, pages=[1], max_pages=1
        )


def test_completion_message_distinguishes_release_block_from_runtime_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
):
    source = tmp_path / "book.pdf"
    output = tmp_path / "outputs"
    output.mkdir()
    (output / "book.release-report.json").write_text(
        json.dumps({"final_ready": False, "violation_count": 7}),
        encoding="utf-8",
    )

    _print_translation_outcome(tmp_path, source)

    message = capsys.readouterr().out
    assert "without a runtime crash" in message
    assert "BLOCKED" in message
    assert "7 violation(s)" in message
