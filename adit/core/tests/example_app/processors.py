import signal
import tempfile
from pathlib import Path

from ...errors import DicomError, IncompleteFetchError, RetriableDicomError
from ...models import DicomTask
from ...processors import DicomTaskProcessor
from ...types import ProcessingResult
from .models import ExampleAppSettings, ExampleTransferTask

HANGING_MESSAGE = "Hanging ..."


class ExampleProcessor(DicomTaskProcessor):
    """Behaves as the patient ID of the task says.

    A mock can't reach the processor, as it runs in a child of the fork server. The task
    itself does, through the database.
    """

    app_name = "Example"
    dicom_task_class = ExampleTransferTask
    app_settings_class = ExampleAppSettings

    def process(self) -> ProcessingResult:
        assert isinstance(self.dicom_task, ExampleTransferTask)

        match self.dicom_task.patient_id:
            case "succeed":
                return {"status": DicomTask.Status.SUCCESS, "message": "Success!", "log": "Log"}
            case "fail":
                return {"status": DicomTask.Status.FAILURE, "message": "Failure!", "log": ""}
            case "raise":
                raise Exception("Unexpected error!")
            case "raise-dicom-error":
                raise DicomError("Permanent error!")
            case "raise-retriable":
                raise RetriableDicomError("Retriable error!")
            case "raise-incomplete-fetch":
                raise IncompleteFetchError("1.2.3", 1, 4, ["1.2.3.1"])
            case "hang":
                # Only SIGKILL ends it
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                folder = Path(tempfile.mkdtemp(prefix="adit_"))
                self.dicom_task.message = HANGING_MESSAGE
                self.dicom_task.save()
                # Still writes files while the process is being ended
                while True:
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "image.dcm").touch()
            case unknown:
                raise AssertionError(f"Unknown behavior: {unknown}")
