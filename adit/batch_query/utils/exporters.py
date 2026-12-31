from collections.abc import Iterator
from typing import Any

from adit.core.templatetags.core_extras import person_name_from_dicom
from adit.core.utils.excel_export import ExcelExport

from ..models import BatchQueryJob, BatchQueryResult, BatchQueryTask


def export_results(job: BatchQueryJob) -> ExcelExport:
    query_tasks = job.tasks.prefetch_related("results").all()

    has_pseudonyms = False
    has_series = False
    for query_task in query_tasks:
        if query_task.pseudonym:
            has_pseudonyms = True
        if query_task.series_description or query_task.series_numbers:
            has_series = True

    # The file can be used for a batch transfer, which reads the first sheet
    export = ExcelExport()
    export.add_sheet(
        "Results",
        get_header(has_pseudonyms, has_series),
        (
            row
            for query_task in query_tasks
            for row in get_result_rows(query_task, has_pseudonyms, has_series)
        ),
    )
    return export


def get_header(has_pseudonyms: bool, has_series: bool) -> list[str]:
    header = []

    if has_pseudonyms:
        header.append("Pseudonym")

    header.extend(
        [
            "PatientID",
            "PatientName",
            "BirthDate",
            "ModalitiesInStudy",
            "StudyDate",
            "StudyTime",
            "StudyDescription",
            "NumberOfStudyRelatedInstances",
            "AccessionNumber",
            "StudyInstanceUID",
        ]
    )

    if has_series:
        header.extend(
            [
                "SeriesInstanceUID",
                "SeriesDescription",
                "SeriesNumber",
            ]
        )

    return header


def get_result_rows(
    query_task: BatchQueryTask, has_pseudonyms: bool, has_series: bool
) -> Iterator[list[Any]]:
    result: BatchQueryResult
    for result in query_task.results.all():
        patient_name = person_name_from_dicom(result.patient_name)
        modalities = ", ".join(result.modalities) if result.modalities else ""

        result_row = []

        if has_pseudonyms:
            result_row.append(result.pseudonym)

        result_row.extend(
            [
                result.patient_id,
                patient_name,
                result.patient_birth_date,
                modalities,
                result.study_date,
                result.study_time,
                result.study_description,
                result.image_count,
                result.accession_number,
                result.study_uid,
            ]
        )

        if has_series:
            result_row.extend(
                [
                    result.series_uid,
                    result.series_description,
                    result.series_number,
                ]
            )

        yield result_row
