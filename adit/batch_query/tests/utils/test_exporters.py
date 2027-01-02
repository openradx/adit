import datetime
from io import BytesIO

import pytest
from openpyxl import load_workbook
from openpyxl.cell.cell import Cell

from adit.batch_transfer.parsers import BatchTransferFileParser

from ...factories import BatchQueryJobFactory, BatchQueryResultFactory, BatchQueryTaskFactory
from ...models import BatchQueryJob
from ...utils.exporters import export_results


def _create_job(**result_fields) -> BatchQueryJob:
    job = BatchQueryJobFactory.create()
    query = BatchQueryTaskFactory.create(job=job)
    BatchQueryResultFactory.create(job=job, query=query, **result_fields)
    return job


def _export(job: BatchQueryJob) -> BytesIO:
    return BytesIO(export_results(job).save())


def _read_cells(file: BytesIO) -> dict[str, Cell]:
    header, row = load_workbook(file).worksheets[0].iter_rows()
    return {str(name.value): cell for name, cell in zip(header, row, strict=True)}  # type: ignore


@pytest.mark.django_db
@pytest.mark.parametrize(
    "text", ["=1+1", "+1", "-1", "@SUM(1)", " =1+1", "#N/A", "0012", "00000", "1E5", "TRUE"]
)
def test_export_results_stores_text_unchanged_in_string_cells(text: str):
    text_fields = {
        "pseudonym": "Pseudonym",
        "patient_id": "PatientID",
        "patient_name": "PatientName",
        "accession_number": "AccessionNumber",
        "study_description": "StudyDescription",
        "series_description": "SeriesDescription",
        "series_number": "SeriesNumber",
    }
    job = _create_job(**dict.fromkeys(text_fields, text))

    cells = _read_cells(_export(job))

    for column in text_fields.values():
        assert (cells[column].data_type, cells[column].value) == ("s", text), column
        assert cells[column].quotePrefix, column


@pytest.mark.django_db
def test_export_results_keeps_other_values():
    job = _create_job(
        study_date=datetime.date(2024, 5, 6),
        study_time=datetime.time(9, 30),
        image_count=42,
        study_description="",
    )

    cells = _read_cells(_export(job))

    assert cells["StudyDate"].value == datetime.datetime(2024, 5, 6)
    assert cells["StudyTime"].value == "09:30:00"
    assert cells["NumberOfStudyRelatedInstances"].value == 42
    assert cells["StudyDescription"].value is None


@pytest.mark.django_db
def test_exported_results_can_be_loaded_as_batch_transfer_file():
    job = _create_job(
        patient_id="0012345",
        pseudonym="=1+1",
        study_uid="1.2.3",
        series_uid="1.2.3.4",
        study_description="=1+1",
    )

    tasks = BatchTransferFileParser(can_transfer_unpseudonymized=True).parse(_export(job), None)

    assert len(tasks) == 1
    assert tasks[0].patient_id == "0012345"
    assert tasks[0].pseudonym == "=1+1"
    assert tasks[0].study_uid == "1.2.3"
    assert tasks[0].series_uids == ["1.2.3.4"]


@pytest.mark.django_db
def test_file_with_notes_can_be_loaded_as_batch_transfer_file():
    job = _create_job(
        patient_id="0012345", pseudonym="T1_x0041_", study_uid="1.2.3", study_description="a\x0bb"
    )

    file = _export(job)

    assert load_workbook(file).sheetnames == ["Results", "Notes"]
    tasks = BatchTransferFileParser(can_transfer_unpseudonymized=True).parse(file, None)
    assert [(task.patient_id, task.pseudonym) for task in tasks] == [("0012345", "T1_x0041_")]
