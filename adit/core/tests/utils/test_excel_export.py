from collections.abc import Iterator
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook, load_workbook
from pytest_mock import MockerFixture

from adit.core.utils.excel_export import (
    MAX_TEXT_LENGTH,
    ExcelExport,
    TooManyRowsError,
    decode_cell_text,
)


def _export(*values: Any) -> Workbook:
    export = ExcelExport()
    export.add_sheet("Data", ["value"], [[value] for value in values])
    return load_workbook(BytesIO(export.save()))


@pytest.mark.parametrize(
    "text",
    [
        "0012345",
        "00000",
        "12345678901234567890",
        "1E5",
        "1-2",
        "01.02",
        "=1+1",
        "+1",
        "-1",
        "＠SUM(1)",
        "@SUM(1)",
        "#N/A",
        "TRUE",
        "Größe: äöüß",
        "a;b",
        "a\nb",
        "a\tb",
        " text ",
        "'quoted'",
        "<b>&amp;</b>",
    ],
)
def test_text_is_unchanged_in_string_cell(text: str):
    workbook = _export(text)

    cell = workbook["Data"]["A2"]
    assert (cell.data_type, cell.value) == ("s", text)
    assert cell.quotePrefix
    assert cell.number_format == "@"
    assert workbook.sheetnames == ["Data"]


@pytest.mark.parametrize("value", [0, -5, 300, 1.5, -0.25, 10**15 - 1])
def test_number_is_number_cell(value: float):
    cell = _export(value)["Data"]["A2"]

    assert (cell.data_type, cell.value) == ("n", value)
    assert cell.number_format == "General"


@pytest.mark.parametrize(
    "value,text",
    [
        (10**15, "1000000000000000"),
        (float("nan"), "nan"),
        (float("inf"), "inf"),
        (True, "yes"),
        (False, "no"),
        (date(1899, 12, 31), "1899-12-31"),
        (datetime(1850, 1, 2, 3, 4), "1850-01-02T03:04:00"),
    ],
)
def test_value_without_excel_type_is_text(value: Any, text: str):
    cell = _export(value)["Data"]["A2"]

    assert (cell.data_type, cell.value) == ("s", text)


def test_date_is_date_cell(settings):
    settings.TIME_ZONE = "Europe/Berlin"

    sheet = _export(date(1900, 1, 1), datetime(2024, 12, 31, 23, 30, tzinfo=UTC))["Data"]

    assert sheet["A2"].is_date
    assert sheet["A2"].value == datetime(1900, 1, 1)
    assert sheet["A3"].is_date
    assert sheet["A3"].value == datetime(2025, 1, 1, 0, 30)


@pytest.mark.parametrize("value", [None, ""])
def test_missing_value_is_empty_cell(value: str | None):
    export = ExcelExport()
    export.add_sheet("Data", ["a", "b"], [[value, "x"]])

    sheet = load_workbook(BytesIO(export.save()))["Data"]

    assert sheet["A2"].value is None
    assert sheet["B2"].value == "x"


def test_only_empty_text_has_text_format():
    export = ExcelExport()
    export.add_sheet("Data", ["text", "missing"], [["", None]])

    sheet = load_workbook(BytesIO(export.save()))["Data"]

    assert sheet["A2"].number_format == "@"
    assert sheet["B2"].number_format == "General"


def test_header_is_text():
    export = ExcelExport()
    export.add_sheet("Data", ["=1+1"], [])

    cell = load_workbook(BytesIO(export.save()))["Data"]["A1"]

    assert (cell.data_type, cell.value) == ("s", "=1+1")


def test_control_characters_are_replaced_and_noted():
    workbook = _export("ok", "a\x00b\x1fc\uffff")

    assert workbook["Data"]["A3"].value == "a\ufffdb\ufffdc\ufffd"
    header, row = workbook["Notes"].iter_rows(values_only=True)
    assert header == ("Sheet", "Cell", "Note")
    assert row == ("Data", "A3", "3 control characters replaced by \ufffd.")


@pytest.mark.parametrize("text", ["a\r\nb", "a\rb"])
def test_line_breaks_are_normalized(text: str):
    assert _export(text)["Data"]["A2"].value == "a\nb"


@pytest.mark.parametrize(
    "text,stored_text",
    [
        ("T1_x0041_", "T1_x005F_x0041_"),
        ("_x0041_x0042_", "_x005F_x0041_x005F_x0042_"),
        ("_x005F_", "_x005F_x005F_"),
        ("a_x41_b", "a_x41_b"),
    ],
)
def test_character_code_is_escaped(text: str, stored_text: str):
    # Excel shows "_x005F_" as "_", openpyxl reads it as it is stored
    assert _export(text)["Data"]["A2"].value == stored_text
    assert decode_cell_text(stored_text) == text


@pytest.mark.parametrize("character", ["x", "\N{BONE}"])
def test_long_text_is_shortened_and_noted(character: str):
    def length(text: str) -> int:
        return len(text.encode("utf-16-le")) // 2

    count = MAX_TEXT_LENGTH // length(character)
    longest_text = character * count

    workbook = _export(longest_text, longest_text + "yy")

    assert workbook["Data"]["A2"].value == longest_text
    shortened = str(workbook["Data"]["A3"].value)
    note = f"Text shortened, it has {length(longest_text) + 2:,} characters."
    assert MAX_TEXT_LENGTH - 1 <= length(shortened) <= MAX_TEXT_LENGTH
    assert shortened.startswith(character * 1000)
    assert shortened.endswith(f"{character} [... {note}]")
    assert list(workbook["Notes"].iter_rows(min_row=2, values_only=True)) == [("Data", "A3", note)]


def test_text_that_is_too_long_after_escaping_is_shortened():
    text = "_x0041_" * (MAX_TEXT_LENGTH // 7)

    shortened = str(_export(text)["Data"]["A2"].value)

    assert len(shortened) <= MAX_TEXT_LENGTH
    assert shortened.endswith(f" [... Text shortened, it has {len(text):,} characters.]")


def test_number_of_notes_is_limited(mocker: MockerFixture):
    mocker.patch("adit.core.utils.excel_export.MAX_NOTES", 2)

    notes = _export(*["\x00"] * 5)["Notes"]

    assert [cell.value for cell in notes["C"]][-1] == "3 more cells"
    assert notes.max_row == 4


def test_too_many_rows_are_refused(mocker: MockerFixture):
    mocker.patch("adit.core.utils.excel_export.MAX_ROWS", 3)

    _export("a", "b")
    with pytest.raises(TooManyRowsError):
        _export("a", "b", "c")


def test_temporary_files_are_removed(mocker: MockerFixture, tmp_path: Path):
    mocker.patch("tempfile.tempdir", str(tmp_path))

    def get_rows() -> Iterator[list[str]]:
        yield ["a"]
        assert list(tmp_path.iterdir())
        raise RuntimeError("Database error")

    with pytest.raises(RuntimeError):
        ExcelExport().add_sheet("Data", ["value"], get_rows())

    assert not list(tmp_path.iterdir())
