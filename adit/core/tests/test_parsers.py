from datetime import date, datetime
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from adit.batch_query.models import BatchQueryTask
from adit.batch_query.parsers import BatchQueryFileParser
from adit.core.errors import BatchFileFormatError


def create_batch_file(rows: list[list[Any]], number_formats: dict[str, str] = {}) -> BytesIO:
    workbook = Workbook()
    sheet = workbook.worksheets[0]
    for row in rows:
        sheet.append(row)
    for coordinate, number_format in number_formats.items():
        sheet[coordinate].number_format = number_format

    batch_file = BytesIO()
    workbook.save(batch_file)
    return batch_file


def parse(
    rows: list[list[Any]], number_formats: dict[str, str] = {}
) -> tuple[list[BatchQueryTask], str | None]:
    parser = BatchQueryFileParser()
    tasks = parser.parse(create_batch_file(rows, number_formats), None)
    return tasks, parser.get_number_warning()


def test_identifiers_stored_as_text_are_unchanged():
    tasks, warning = parse(
        [
            ["PatientID", "AccessionNumber", "Pseudonym", "Modality"],
            ["0012345", "00077", "001", "CT"],
        ]
    )

    assert tasks[0].patient_id == "0012345"
    assert tasks[0].accession_number == "00077"
    assert tasks[0].pseudonym == "001"
    assert warning is None


def test_leading_zeros_shown_by_number_format_are_restored():
    tasks, warning = parse(
        [
            ["PatientID", "AccessionNumber", "Pseudonym", "Modality"],
            [12345, 77, 1, "CT"],
            [123456789, 78, 2, "CT"],
        ],
        {
            "A2": "0000000",
            "B2": "00000",
            "C2": "000",
            "A3": "0000000",
            "B3": "00000",
            "C3": "000",
        },
    )

    assert [task.patient_id for task in tasks] == ["0012345", "123456789"]
    assert [task.accession_number for task in tasks] == ["00077", "00078"]
    assert [task.pseudonym for task in tasks] == ["001", "002"]
    assert warning is None


def test_minus_sign_does_not_count_as_digit_of_number_format():
    tasks, warning = parse([["PatientID", "Modality"], [-12, "CT"]], {"A2": "00000"})

    assert tasks[0].patient_id == "-00012"
    assert warning is None


@pytest.mark.parametrize("number_format", ["General", "00000"])
def test_identifiers_stored_as_fractional_numbers_cause_warning(number_format: str):
    tasks, warning = parse([["PatientID", "Modality"], [12.5, "CT"]], {"A2": number_format})

    assert tasks[0].patient_id == "12.5"
    assert warning is not None
    assert "(PatientID on line 2)" in warning


@pytest.mark.parametrize("number_format", ["General", "0", "#,##0", "0.00", "0000000;-0000000"])
def test_identifiers_stored_as_plain_numbers_cause_warning(number_format: str):
    tasks, warning = parse(
        [
            ["PatientID", "AccessionNumber", "Modality"],
            [12345, "00077", "CT"],
            ["0012346", 78, "CT"],
            [12347, None, "CT"],
        ],
        {"A2": number_format},
    )

    assert [task.patient_id for task in tasks] == ["12345", "0012346", "12347"]
    assert warning is not None
    assert "(PatientID on lines 2, 4; AccessionNumber on line 3)" in warning


def test_warning_lists_only_first_lines():
    _, warning = parse([["PatientID", "Modality"], *([number, "CT"] for number in range(1, 16))])

    assert warning is not None
    assert "(PatientID on lines 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 and 5 more)" in warning


def test_warning_is_reset_for_next_file():
    parser = BatchQueryFileParser()

    parser.parse(create_batch_file([["PatientID", "Modality"], [1, "CT"]]), None)
    assert parser.get_number_warning() is not None

    parser.parse(create_batch_file([["PatientID", "Modality"], ["1", "CT"]]), None)
    assert parser.get_number_warning() is None


def test_numbers_in_other_columns_cause_no_warning():
    tasks, warning = parse(
        [["PatientID", "SeriesNumber", "Modality"], ["1001", 3, "CT"]], {"B2": "000"}
    )

    assert tasks[0].series_numbers == ["3"]
    assert warning is None


def test_date_cells_are_parsed():
    tasks, _ = parse(
        [
            ["PatientID", "From", "Until", "Modality"],
            ["1001", date(2024, 1, 2), datetime(2024, 1, 3), "CT"],
        ]
    )

    assert tasks[0].study_date_start == date(2024, 1, 2)
    assert tasks[0].study_date_end == date(2024, 1, 3)


def test_missing_values_are_ignored():
    tasks, _ = parse(
        [
            ["PatientID", "AccessionNumber", "StudyDescription", "Modality"],
            ["1001", "N/A", "#N/A", "CT"],
            ["NA"],
        ]
    )

    assert len(tasks) == 1
    assert tasks[0].accession_number == ""
    assert tasks[0].study_description == ""


def test_blank_rows_count_as_lines():
    tasks, _ = parse([["PatientID", "Modality"], ["1001", "CT"], [], ["1002", "CT"]])

    assert [task.lines for task in tasks] == [[2], [4]]


def test_sheet_with_wrong_dimensions_is_read_completely():
    batch_file = create_batch_file([["PatientID", "Modality"], ["1001", "CT"], ["1002", "MR"]])
    changed_file = BytesIO()
    with ZipFile(batch_file) as source, ZipFile(changed_file, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert b'<dimension ref="A1:B3"' in content
                content = content.replace(b'<dimension ref="A1:B3"', b'<dimension ref="A1"')
            target.writestr(name, content)

    tasks = BatchQueryFileParser().parse(changed_file, None)

    assert [(task.patient_id, task.modalities) for task in tasks] == [
        ("1001", ["CT"]),
        ("1002", ["MR"]),
    ]


def test_zip_file_without_workbook_raises_format_error():
    batch_file = BytesIO()
    with ZipFile(batch_file, "w") as archive:
        archive.writestr("readme.txt", "no workbook")

    with pytest.raises(BatchFileFormatError):
        BatchQueryFileParser().parse(batch_file, None)


def test_damaged_sheet_raises_format_error():
    batch_file = create_batch_file([["PatientID", "Modality"], [1001, "CT"]])
    damaged_file = BytesIO()
    with ZipFile(batch_file) as source, ZipFile(damaged_file, "w") as target:
        for name in source.namelist():
            content = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert b"<v>1001</v>" in content
                content = content.replace(b"<v>1001</v>", b"<v>abc</v>")
            target.writestr(name, content)

    with pytest.raises(BatchFileFormatError):
        BatchQueryFileParser().parse(damaged_file, None)
