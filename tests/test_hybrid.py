from book_translator.hybrid import classify_math_statement


def test_binary_and_wildcard_diagram_labels_bypass_translation():
    assert classify_math_statement("1110") == "diagram_notation"
    assert classify_math_statement("10*1\n1001") == "diagram_notation"
    assert classify_math_statement("***") == "diagram_notation"
    assert classify_math_statement("0") == "diagram_notation"


def test_ordinary_prose_is_not_diagram_notation():
    assert classify_math_statement("Binary tree traversal") is None
