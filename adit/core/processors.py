import abc
import logging
import os
import subprocess
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pglock
from django.conf import settings
from django.utils import timezone
from pydicom import Dataset

from adit.core.utils.dicom_manipulator import DicomManipulator
from adit.core.utils.dicom_to_nifti_converter import DicomToNiftiConverter

from .errors import DcmToNiftiConversionError, DicomError, ErrorKind
from .models import DicomAppSettings, DicomNode, DicomTask, TransferJob, TransferTask
from .types import DicomLogEntry, ProcessingResult
from .utils.dicom_dataset import QueryDataset, ResultDataset
from .utils.dicom_operator import DicomOperator
from .utils.dicom_utils import write_dataset
from .utils.pseudonymizer import Pseudonymizer, compute_seed
from .utils.sanitize import sanitize_filename

logger = logging.getLogger(__name__)


class DicomTaskProcessor(abc.ABC):
    app_name: str
    dicom_task_class: type[DicomTask]
    app_settings_class: type[DicomAppSettings]
    logs: list[DicomLogEntry] = []

    def __init__(self, dicom_task: DicomTask) -> None:
        self.dicom_task = dicom_task

    def is_suspended(self) -> bool:
        app_settings = self.app_settings_class.get()
        assert isinstance(app_settings, DicomAppSettings)
        return app_settings.suspended

    @abc.abstractmethod
    def process(self) -> ProcessingResult:
        """Does the actual work of processing the dicom task.

        Should return a tuple of the final status of that task, a message that is
        stored in the task model and a list of log entries (e.g. warnings).
        """
        ...


class TransferTaskProcessor(DicomTaskProcessor):
    def __init__(self, dicom_task: DicomTask) -> None:
        assert isinstance(dicom_task, TransferTask)
        self.transfer_task = dicom_task

        source = self.transfer_task.source
        assert source.node_type == DicomNode.NodeType.SERVER
        self.source_operator = DicomOperator(source.dicomserver)

        self.dest_operator = None
        destination = self.transfer_task.destination
        if destination.node_type == DicomNode.NodeType.SERVER:
            self.dest_operator = DicomOperator(destination.dicomserver)

    def _get_logs(self) -> list[DicomLogEntry]:
        logs: list[DicomLogEntry] = []
        logs.extend(self.source_operator.get_logs())
        if self.dest_operator:
            logs.extend(self.dest_operator.get_logs())
        logs.extend(self.logs)
        return logs

    def process(self) -> ProcessingResult:
        if self.dest_operator:
            self._transfer_to_server()
        elif self.transfer_task.job.archive_password:
            self._transfer_to_archive()
        elif self.transfer_task.job.convert_to_nifti:
            self._transfer_to_nifti()
        else:
            self._transfer_to_folder()

        status: TransferTask.Status = TransferTask.Status.SUCCESS
        message: str = "Transfer task completed successfully."
        logs = self._get_logs()
        for log in logs:
            if log["level"] == "Warning":
                status = TransferTask.Status.WARNING
                message = log["title"]

        return {
            "status": status,
            "message": message,
            "log": "\n".join([log["message"] for log in logs]),
        }

    def _transfer_to_server(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adit_") as tmpdir:
            patient_folder = self._download_to_folder(Path(tmpdir))
            assert self.dest_operator
            self.dest_operator.upload_images(patient_folder)

    def _transfer_to_archive(self) -> None:
        assert self.transfer_task.destination.node_type == DicomNode.NodeType.FOLDER
        job = self.transfer_task.job
        archive_folder = Path(self.transfer_task.destination.dicomfolder.path)
        archive_path = archive_folder / f"{self._create_destination_name()}.{job.archive_format}"

        with tempfile.TemporaryDirectory(prefix="adit_") as tmpdir:
            if job.convert_to_nifti:
                # The file names only contain the number and description of the series. In a
                # folder, dcm2niix itself avoids the names of existing files, but in the archive
                # 7z would replace those of a study with the same date, time and modalities.
                patient_folder = self._download_as_nifti(
                    Path(tmpdir), study_folder_suffix=f"-{self.transfer_task.pk}"
                )
                if not patient_folder:
                    return
            else:
                patient_folder = self._download_to_folder(Path(tmpdir))

            # 7z replaces the archive with a new one, so if several workers add their studies
            # at the same time, only those of the last one are kept. By default, pglock goes on
            # without the lock if the database refuses it, e.g. because of a lock_timeout.
            with pglock.advisory(
                f"{job._meta.label_lower}_{job.pk}_archive", side_effect=pglock.Raise
            ):
                if not archive_path.is_file():
                    self._create_archive(archive_path)
                self._add_to_archive(archive_path, patient_folder)

    def _create_archive(self, archive_path: Path) -> None:
        logger.debug(f"Creating archive at {archive_path}")

        with tempfile.TemporaryDirectory(prefix="adit_") as tmpdir:
            readme_path = Path(tmpdir) / "INDEX.txt"
            with open(readme_path, "w", encoding="utf-8") as readme_file:
                readme_file.write(
                    f"Archive created by {self.transfer_task.job} at {timezone.now()}."
                )
            self._add_to_archive(archive_path, readme_path)

    def _add_to_archive(self, archive_path: Path, path_to_add: Path) -> None:
        """Add a file or folder to the archive, which is created if it does not exist."""
        job = self.transfer_task.job
        cmd = ["7z", "a", "-y", "-mx1", f"-p{job.archive_password}", f"-t{job.archive_format}"]
        if job.archive_format == TransferJob.ArchiveFormat.SEVEN_ZIP:
            cmd.append("-mhe=on")  # also encrypts the names of the files and folders
        cmd.extend([str(archive_path), str(path_to_add)])

        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace"
        )
        if proc.returncode != 0:
            raise DicomError(
                f"Failed to add path {path_to_add} to archive {archive_path}: {proc.stderr}"
            )

    def _transfer_to_nifti(self) -> None:
        assert self.transfer_task.destination.node_type == DicomNode.NodeType.FOLDER
        nifti_folder = Path(self.transfer_task.destination.dicomfolder.path)
        self._download_as_nifti(nifti_folder / self._create_destination_name())

    def _download_as_nifti(
        self, download_folder: Path, study_folder_suffix: str = ""
    ) -> Path | None:
        """Download the study and store it as NIfTI files in the folder.

        Returns the folder of the patient, or None if there is nothing to convert.
        """
        excluded = settings.MODALITIES_EXCLUDED_FROM_NIFTI_CONVERSION
        series_uids_override = None

        if excluded:
            task_series_uids = set(self.transfer_task.series_uids)
            convertible = []
            for s in self.source_operator.find_series(
                QueryDataset.create(
                    PatientID=self.transfer_task.patient_id,
                    StudyInstanceUID=self.transfer_task.study_uid,
                )
            ):
                if task_series_uids and s.SeriesInstanceUID not in task_series_uids:
                    continue
                modality = getattr(s, "Modality", None)
                if modality in excluded:
                    logger.debug(
                        f"Skipping series {s.SeriesInstanceUID} "
                        f"(modality {modality} excluded from NIfTI conversion)"
                    )
                else:
                    convertible.append(s)

            if not convertible:
                self.logs.append(
                    {
                        "level": "Warning",
                        "title": "NIfTI conversion skipped",
                        "message": "All series have modalities excluded from NIfTI conversion.",
                    }
                )
                return None

            series_uids_override = [s.SeriesInstanceUID for s in convertible]

        with tempfile.TemporaryDirectory(prefix="adit_") as tmpdir:
            # dcm2niix needs private elements, and only its output leaves the temporary folder
            patient_folder = self._download_to_folder(
                Path(tmpdir),
                series_uids_override=series_uids_override,
                keep_private_elements=True,
            )
            subfolders = [f for f in patient_folder.iterdir() if f.is_dir()]
            assert len(subfolders) == 1
            nifti_patient_folder = download_folder / patient_folder.name
            nifti_folder = nifti_patient_folder / f"{subfolders[0].name}{study_folder_suffix}"
            converter = DicomToNiftiConverter()
            try:
                converter.convert(patient_folder, nifti_folder)
            except DcmToNiftiConversionError as exc:
                if exc.kind not in (
                    ErrorKind.PARTIAL_CONVERSION,
                    ErrorKind.NO_VALID_DICOM,
                    ErrorKind.NO_SPATIAL_DATA,
                ):
                    raise
                self.logs.append(
                    {
                        "level": "Warning",
                        "title": "NIfTI conversion warning",
                        "message": str(exc),
                    }
                )

        return nifti_patient_folder

    def _transfer_to_folder(self) -> None:
        assert self.transfer_task.destination.node_type == DicomNode.NodeType.FOLDER
        dicom_folder = Path(self.transfer_task.destination.dicomfolder.path)
        download_folder = dicom_folder / self._create_destination_name()
        self._download_to_folder(download_folder)

    def _create_destination_name(self) -> str:
        transfer_job = self.transfer_task.job
        name = "adit_"
        name += transfer_job._meta.app_label + "_"
        name += str(transfer_job.pk) + "_"
        name += transfer_job.created.strftime("%Y%m%d") + "_"
        name += transfer_job.owner.username
        return sanitize_filename(name)

    def _download_to_folder(
        self,
        download_folder: Path,
        series_uids_override: list[str] | None = None,
        keep_private_elements: bool = False,
    ) -> Path:
        pseudonym = self.transfer_task.pseudonym or None
        if pseudonym:
            patient_folder = download_folder / sanitize_filename(pseudonym)
        else:
            patient_folder = download_folder / sanitize_filename(self.transfer_task.patient_id)

        study = self._find_study()
        modalities = study.ModalitiesInStudy

        exclude_modalities = settings.EXCLUDE_MODALITIES
        if pseudonym and exclude_modalities:
            # When we download the study we will exclude the specified modalities, but only
            # if we are pseudonymizing the study, see also _download_study().
            modalities = [modality for modality in modalities if modality not in exclude_modalities]

        # If some series are explicitly chosen then check if their Series Instance UIDs
        # are correct and only use those modalities for the name of the study folder.
        series_uids = (
            series_uids_override
            if series_uids_override is not None
            else self.transfer_task.series_uids
        )
        if series_uids:
            modalities = set()
            for series_uid in series_uids:
                # TODO: this seems to be very ineffective as we do a c-find for every series
                # in a study and check if it is a wanted series. Better fetch all series of
                # a study and check then.
                for series in self._find_series_list(series_uid=series_uid):
                    modalities.add(series.Modality)

        study_date = study.StudyDate
        study_time = study.StudyTime
        modalities = ",".join(modalities)
        prefix = f"{study_date.strftime('%Y%m%d')}-{study_time.strftime('%H%M%S')}"
        study_folder = patient_folder / f"{prefix}-{modalities}"
        os.makedirs(study_folder, exist_ok=True)

        dicom_manipulator = DicomManipulator(
            Pseudonymizer(seed=compute_seed(pseudonym), keep_private_elements=keep_private_elements)
        )

        modifier = partial(
            dicom_manipulator.manipulate,
            pseudonym=pseudonym,
            trial_protocol_id=self.transfer_task.job.trial_protocol_id,
            trial_protocol_name=self.transfer_task.job.trial_protocol_name,
        )

        if series_uids:
            self._download_study(
                study.PatientID,
                study.StudyInstanceUID,
                study_folder,
                modifier,
                series_uids=series_uids,
            )
        else:
            self._download_study(
                study.PatientID,
                study.StudyInstanceUID,
                study_folder,
                modifier,
            )

        return patient_folder

    def _find_study(self) -> ResultDataset:
        studies = list(
            self.source_operator.find_studies(
                QueryDataset.create(
                    PatientID=self.transfer_task.patient_id,
                    StudyInstanceUID=self.transfer_task.study_uid,
                )
            )
        )

        if len(studies) == 0:
            # It could be that the PatientID of the patient changed, because the patient was
            # reassigned to another patient (e.g. if it is an external investigation).
            # So we try to find the study with the StudyInstanceUID only and later warn
            # that there PatientIDs differ (see below).
            studies = list(
                self.source_operator.find_studies(
                    QueryDataset.create(StudyInstanceUID=self.transfer_task.study_uid)
                )
            )

        if len(studies) == 0:
            raise DicomError(
                f"No study found with Study Instance UID {self.transfer_task.study_uid}."
            )
        if len(studies) > 1:
            raise DicomError(
                f"Multiple studies found with Study Instance UID {self.transfer_task.study_uid}."
            )

        study = studies[0]
        task_patient_id = self.transfer_task.patient_id
        study_patient_id = study.PatientID
        if task_patient_id != study_patient_id:
            self.logs.append(
                {
                    "level": "Warning",
                    "title": "Mismatching PatientIDs",
                    "message": (
                        "Mismatching PatientID in the transfer task "
                        f"({task_patient_id}) and the found study ({study_patient_id})."
                    ),
                }
            )

        return study

    def _find_series_list(self, series_uid: str) -> list[ResultDataset]:
        series_list = list(
            self.source_operator.find_series(
                QueryDataset.create(
                    PatientID=self.transfer_task.patient_id,
                    StudyInstanceUID=self.transfer_task.study_uid,
                )
            )
        )

        results = []
        for series in series_list:
            if series.SeriesInstanceUID == series_uid:
                results.append(series)

        if len(results) == 0:
            raise DicomError(f"No series found with Series Instance UID {series_uid}.")
        if len(results) > 1:
            raise DicomError(f"Multiple series found with Series Instance UID {series_uid}.")

        return results

    def _download_study(
        self,
        patient_id: str,
        study_uid: str,
        study_folder: Path,
        modifier: Callable,
        series_uids: list[str] | None = None,
    ) -> None:
        def callback(ds: Dataset | None) -> None:
            if ds is None:
                return

            modifier(ds)

            final_folder: Path
            if settings.CREATE_SERIES_SUB_FOLDERS:
                series_number = ds.get("SeriesNumber")
                if not series_number:
                    series_folder_name = ds.SeriesInstanceUID
                else:
                    series_description = ds.get("SeriesDescription", "Undefined")
                    series_folder_name = f"{series_number}-{series_description}"
                series_folder_name = sanitize_filename(series_folder_name)
                final_folder = study_folder / series_folder_name
            else:
                final_folder = study_folder

            final_folder.mkdir(parents=True, exist_ok=True)
            file_name = sanitize_filename(f"{ds.SOPInstanceUID}.dcm")
            file_path = final_folder / file_name
            write_dataset(ds, file_path)

        pseudonymize = bool(self.transfer_task.pseudonym)
        exclude_modalities = settings.EXCLUDE_MODALITIES

        if series_uids:
            # If specific series are selected we transfer only those series. When pseudonymizing
            # we have to check if a modality should be excluded.
            if pseudonymize and exclude_modalities:
                filtered_series = []
                for series_uid in series_uids:
                    series_list = list(
                        self.source_operator.find_series(
                            QueryDataset.create(
                                PatientID=patient_id,
                                StudyInstanceUID=study_uid,
                                SeriesInstanceUID=series_uid,
                            )
                        )
                    )
                    if not series_list:
                        logger.warning(f"Series with UID {series_uid} not found.")
                        continue

                    assert len(series_list) == 1
                    series = series_list[0]

                    if series.Modality in exclude_modalities:
                        continue

                    filtered_series.append(series)

                series_uids = [series.SeriesInstanceUID for series in filtered_series]

            for series_uid in series_uids:
                self.source_operator.fetch_series(
                    patient_id=patient_id,
                    study_uid=study_uid,
                    series_uid=series_uid,
                    callback=callback,
                )

        elif pseudonymize:
            # If the whole study should be transferred and pseudonymized, we transfer on the
            # series level to exclude the specified modalities.
            series_list = list(
                self.source_operator.find_series(
                    QueryDataset.create(PatientID=patient_id, StudyInstanceUID=study_uid)
                )
            )
            for series in series_list:
                series_uid = series.SeriesInstanceUID
                modality = series.Modality
                if modality in settings.EXCLUDE_MODALITIES:
                    continue

                self.source_operator.fetch_series(patient_id, study_uid, series_uid, callback)

        else:
            # Without pseudonymization we transfer the whole study as it is.
            self.source_operator.fetch_study(
                patient_id=patient_id,
                study_uid=study_uid,
                callback=callback,
            )
