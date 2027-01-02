from enum import Enum
from itertools import chain
from typing import Any


class DicomError(Exception):
    """Base exception for all DICOM-related errors.

    Use this for permanent failures that should not be retried automatically,
    such as invalid UIDs, missing configuration, or data validation errors.
    """

    pass


class RetriableDicomError(DicomError):
    """DICOM error caused by transient issues that should trigger automatic retry.

    This exception indicates temporary problems that may resolve on retry,
    such as:
    - Network timeouts or connection failures
    - HTTP 503 (Service Unavailable) or 429 (Rate Limit)
    - Temporary server unavailability
    - Transient database locks

    The stamina retry decorator and Procrastinate task queue will automatically
    retry operations that raise this exception.
    """

    pass


class AssociationLostError(RetriableDicomError):
    """The association ended during a DIMSE operation (timeout, abort or invalid response)."""

    pass


class OperationAbortedError(DicomError):
    """The operation was aborted on our side, as nobody needs its result anymore.

    Not retriable, so that it also ends the retries of the operation.
    """

    pass


class FormatNotAcceptedError(DicomError):
    """The server does not accept the type of an image with its transfer syntax."""

    pass


class SopClassNotAcceptedError(FormatNotAcceptedError):
    """The server does not accept the type of an image with any transfer syntax."""

    pass


class IncompleteFetchError(RetriableDicomError):
    """Images of a C-MOVE download are still missing after all re-fetch rounds.

    Retriable like any RetriableDicomError. Carries the SOPInstanceUIDs of the missing images
    that are known to report or handle exactly those images. Images the PACS reports as sent
    that no C-FIND listed are missing as well, but have no known SOPInstanceUID.
    """

    def __init__(
        self, study_uid: str, missing_count: int, image_count: int, missing_image_uids: list[str]
    ) -> None:
        super().__init__(
            f"{missing_count} of {image_count} images of study {study_uid} "
            "could not be fetched with C-MOVE."
        )
        self.study_uid = study_uid
        self.missing_count = missing_count
        self.image_count = image_count
        self.missing_image_uids = missing_image_uids

    def __reduce__(
        self,
    ) -> tuple[type["IncompleteFetchError"], tuple[str, int, int, list[str]]]:
        # The error leaves the task process pickled. By default an exception is
        # rebuilt from self.args, which only holds the message.
        return (
            type(self),
            (self.study_uid, self.missing_count, self.image_count, self.missing_image_uids),
        )


def is_retriable_http_status(status_code: int) -> bool:
    """Check if an HTTP status code indicates a transient error that should be retried.

    Retriable status codes:
    - 408: Request Timeout
    - 409: Conflict (may resolve on retry)
    - 429: Too Many Requests (rate limiting)
    - 500: Internal Server Error (may be transient)
    - 503: Service Unavailable (server temporarily overloaded)
    - 504: Gateway Timeout

    Args:
        status_code: HTTP status code to check

    Returns:
        True if the status code indicates a retriable error, False otherwise
    """
    retriable_status_codes = [408, 409, 429, 500, 503, 504]
    return status_code in retriable_status_codes


class ErrorKind(Enum):
    NO_VALID_DICOM = "no_valid_dicom"
    NO_SPATIAL_DATA = "no_spatial_data"
    PARTIAL_CONVERSION = "partial_conversion"


class DcmToNiftiConversionError(Exception):
    """Exception for DICOM to NIfTI conversion errors. Use kind to distinguish subtypes."""

    def __init__(self, message: str, kind: "ErrorKind | None" = None) -> None:
        super().__init__(message)
        self.kind = kind


class BatchFileSizeError(Exception):
    def __init__(self, batch_tasks_count: int, max_batch_size: int) -> None:
        super().__init__("Too many batch tasks.")

        self.batch_tasks_count = batch_tasks_count
        self.max_batch_size = max_batch_size


class BatchFileFormatError(Exception):
    pass


class BatchFileContentError(Exception):
    """The rows of a batch file are invalid.

    Args:
        mapping: The column name of each serializer field
        data: The rows as passed to the serializer, each with its line numbers in "lines"
        errors: The errors of the list serializer, either of single rows (by row index) or of
            the whole list (as "non_field_errors")
    """

    def __init__(
        self,
        mapping: dict[str, str],
        data: list[dict[str, Any]],
        errors: dict[Any, Any],
    ) -> None:
        super().__init__("Invalid batch data.")

        self.mapping = mapping
        self.data = data
        self.errors = errors

        self.message: str | None = None

    def __str__(self) -> str:
        if self.message is None:
            self.build_error_message()

        assert self.message is not None
        return self.message

    def build_error_message(self) -> None:
        if "non_field_errors" in self.errors:
            # Errors of the whole list, only checked when all rows are valid
            self.message = "".join(f"{error}\n" for error in self.errors["non_field_errors"])
        else:
            self.message = "\n".join(
                self._build_row_message(self.data[index]["lines"], row_errors)
                for index, row_errors in self.errors.items()
            )

    def _build_row_message(self, line_numbers: list[int], row_errors: dict[str, Any]) -> str:
        label = "lines" if len(line_numbers) > 1 else "line"
        message = f"Invalid data on {label} {', '.join(map(str, line_numbers))}:\n"

        for field_name, field_errors in row_errors.items():
            if field_name == "non_field_errors":
                message += " ".join(field_errors) + "\n"
                continue

            if isinstance(field_errors, dict):
                # A list field has its errors by the index of the invalid value. Several
                # values often have the same error, which is only shown once.
                field_errors = dict.fromkeys(chain.from_iterable(field_errors.values()))

            # The line numbers are validated, too, but have no column
            column_name = self.mapping.get(field_name, field_name)
            message += f"{column_name} - {' '.join(field_errors)}\n"

        return message
