import pytest

from adit.core.utils.csv_export import escape_formula, format_cell


@pytest.mark.parametrize(
    "text",
    ["=1+1", "+1", "-1", "@SUM(1)", "\ttext", "\rtext", " =1+1", "  +1", "\t=1+1", "\n=1+1"],
)
def test_escape_formula_prefixes_formula_like_text(text: str):
    assert escape_formula(text) == "'" + text


@pytest.mark.parametrize(
    "text",
    ["", "   ", "CT Thorax", "0012345", "1.2.840.113619.2.55", "2024-01-01", " text", "a = b"],
)
def test_escape_formula_keeps_other_text(text: str):
    assert escape_formula(text) == text


def test_format_cell_escapes_only_text():
    assert format_cell("=1+1") == "'=1+1"
    assert format_cell(-5) == -5
    assert format_cell(None) is None
