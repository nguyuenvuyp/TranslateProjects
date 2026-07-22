from book_translator.agents import QAAgent


def test_deterministic_qa_flags_changed_numbers_and_urls():
    issues = QAAgent.deterministic_issues(
        "Price is 100 at https://example.com",
        "Gia la 200 tai https://wrong.example",
    )

    assert len(issues) == 2


def test_deterministic_qa_rejects_corrupted_source():
    issues = QAAgent.deterministic_issues(
        "/CC/C0/BX/BT/CA/CC/C7/BY/BV/C7/C5/C8", "unchanged"
    )
    assert any("OCR" in issue for issue in issues)


def test_numeric_qa_allows_vietnamese_month_and_punctuation_changes():
    issues = QAAgent.deterministic_issues(
        "Volumes 1, 2, and 3. Revised 30 March 2002.",
        "Các Tập 1, 2 và 3. Sửa đổi ngày 30 tháng 3 năm 2002.",
    )
    assert not any("Numbers" in issue for issue in issues)


def test_numeric_qa_allows_decimal_separator_and_hyphenated_words():
    issues = QAAgent.deterministic_issues(
        "FAST, 1-MINUTE RECHARGING. Height: 5.17 in. Support 24/7.",
        "SẠC NHANH 1 PHÚT. Cao: 5,17 in. Hỗ trợ 24/7.",
    )

    assert not any("Numbers" in issue for issue in issues)


def test_deterministic_qa_requires_inline_latex_byte_for_byte():
    source = r"If $x^\prime \ne y^\prime$, continue."
    valid = r"Nếu $x^\prime \ne y^\prime$, tiếp tục."
    invalid = r"Nếu $x \ne y$, tiếp tục."

    assert "Inline LaTeX spans differ from the source." not in QAAgent.deterministic_issues(
        source, valid
    )
    assert "Inline LaTeX spans differ from the source." in QAAgent.deterministic_issues(
        source, invalid
    )
