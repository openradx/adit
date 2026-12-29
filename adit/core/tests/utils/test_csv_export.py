import csv
import io

import pytest

from adit.core.utils.csv_export import escape_formula, format_cell


@pytest.mark.parametrize(
    "text",
    ["=1+1", "+1", "-1", "@SUM(1)", "\ttext", "\rtext", " =1+1", "  +1"],
)
def test_escape_formula_prefixes_formula_like_text(text: str):
    assert escape_formula(text) == "'" + text


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "CT Thorax",
        "0012345",
        "A-1",
        "1.2.840.113619.2.55",
        "2024-01-01",
        " text",
        "a = b",
        "CT; Thorax",
        "CT;",
        "a;b-c",
        "a, -b",
        "first line\nsecond line",
    ],
)
def test_escape_formula_keeps_other_text(text: str):
    assert escape_formula(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a;=1+1", "a;'=1+1"),
        ("a;+1", "a;'+1"),
        ("a;-1", "a;'-1"),
        ("a;@SUM(1)", "a;'@SUM(1)"),
        ("a; =1+1", "a;' =1+1"),
        ('a;"=1+1"', 'a;\'"=1+1"'),
        ('a; "=1+1"', 'a;\' "=1+1"'),
        ("a;;=1+1;b;-1", "a;;'=1+1;b;'-1"),
        ("a\t=1+1", "a\t'=1+1"),
        ("a\n=1+1", "a\n'=1+1"),
        ("a\r=1+1", "a\r'=1+1"),
        ("a\r\n=1+1", "a\r\n'=1+1"),
        ("=1;=1", "'=1;'=1"),
        ("\t=1+1", "'\t'=1+1"),
        ("\n=1+1", "'\n'=1+1"),
    ],
)
def test_escape_formula_escapes_formula_after_separator(text: str, expected: str):
    assert escape_formula(text) == expected


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
@pytest.mark.parametrize("separator", [";", "\t", "\n", "\r", "\r\n"])
@pytest.mark.parametrize("formula", ["=1+1", " =1+1", '"=1+1"', '""=1+1', "=1+1,5", "-1", ";+1"])
def test_no_reader_finds_a_formula(delimiter: str, separator: str, formula: str):
    cell = format_cell(f"text{separator}{formula}")
    file = io.StringIO(newline="")
    csv.writer(file).writerows([["id", cell, cell, "text"], [cell, 5, cell]])
    file.seek(0)

    cells = [cell for row in csv.reader(file, delimiter=delimiter) for cell in row]

    assert not [cell for cell in cells if cell.lstrip().startswith(("=", "+", "-", "@"))]


def test_format_cell_escapes_only_text():
    assert format_cell("=1+1") == "'=1+1"
    assert format_cell(-5) == -5
    assert format_cell(None) is None
