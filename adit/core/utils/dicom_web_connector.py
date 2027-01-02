import inspect
import logging
import threading
from collections.abc import Callable, Generator
from functools import wraps
from http import HTTPStatus
from os import PathLike
from pathlib import Path
from typing import NoReturn

import requests
from dicomweb_client import DICOMwebClient
from pydicom import Dataset
from pydicom.errors import InvalidDicomError
from requests import HTTPError

from ..errors import (
    DicomError,
    OperationAbortedError,
    RetriableDicomError,
    is_retriable_http_status,
)
from ..models import DicomServer
from ..types import DicomLogEntry
from ..utils.dicom_dataset import QueryDataset, ResultDataset
from ..utils.dicom_utils import read_dataset
from ..utils.retry_config import (
    retry_dicomweb_retrieve,
    retry_dicomweb_search,
    retry_dicomweb_store,
)

logger = logging.getLogger(__name__)

Modifier = Callable[[Dataset], None]

DEFAULT_TIMEOUT = 20

# (connect, read) timeout in seconds of an upload. A PACS may only respond after it has stored
# the image, which can take long for a large one. The read timeout must be shorter than the one
# of AditClient, so that its users get our error response instead of running into a timeout.
STORE_TIMEOUT = (20, 300)


def connect_to_server(timeout: float | tuple[float, float] = DEFAULT_TIMEOUT):
    """
    Creates a DICOMwebClient instance and makes it available as
    `self.dicomweb_client` in the decorated method.
    """

    def decorator(func):
        def setup_dicomweb_client(self: "DicomWebConnector") -> None:
            self._raise_if_aborted()

            logger.debug("Setting up DICOMweb client with url %s", self.server.dicomweb_root_url)

            if not self.server.dicomweb_root_url:
                raise DicomError("Missing DICOMweb root url.")

            headers = {}
            if self.server.dicomweb_authorization_header:
                headers["Authorization"] = self.server.dicomweb_authorization_header

            self.dicomweb_client = DICOMwebClient(
                url=self.server.dicomweb_root_url,
                qido_url_prefix=(
                    self.server.dicomweb_qido_prefix if self.server.dicomweb_qido_prefix else None
                ),
                wado_url_prefix=(
                    self.server.dicomweb_wado_prefix if self.server.dicomweb_wado_prefix else None
                ),
                stow_url_prefix=(
                    self.server.dicomweb_stow_prefix if self.server.dicomweb_stow_prefix else None
                ),
                headers=headers,
                timeout=timeout,
            )

            # An abort can't close a session that is only created meanwhile
            self._raise_if_aborted()

        @wraps(func)
        def gen_wrapper(self: "DicomWebConnector", *args, **kwargs):
            setup_dicomweb_client(self)
            yield from func(self, *args, **kwargs)
            self.dicomweb_client = None

        @wraps(func)
        def func_wrapper(self: "DicomWebConnector", *args, **kwargs):
            setup_dicomweb_client(self)
            result = func(self, *args, **kwargs)
            self.dicomweb_client = None
            return result

        return gen_wrapper if inspect.isgeneratorfunction(func) else func_wrapper

    return decorator


class DicomWebConnector:
    dicomweb_client: DICOMwebClient | None = None

    def __init__(
        self,
        server: DicomServer,
    ) -> None:
        self.server = server

        # TODO: log warnings
        self.logs: list[DicomLogEntry] = []
        self.aborted = threading.Event()

    def abort(self) -> None:
        """Abort all running DICOMweb operations, also from another thread.

        They are not retried, and further ones raise an OperationAbortedError. Closing the
        session doesn't end a response that is already streamed, so its consumer must stop
        reading it.
        """
        self.aborted.set()
        if self.dicomweb_client and self.dicomweb_client._session:
            self.dicomweb_client._session.close()

    def _raise_if_aborted(self) -> None:
        if self.aborted.is_set():
            raise OperationAbortedError(f"The operation on {self.server.ae_title} was aborted.")

    @retry_dicomweb_search
    @connect_to_server()
    def send_qido_rs(
        self, query: QueryDataset, limit_results: int | None = None
    ) -> list[ResultDataset]:
        logger.debug("Sending QIDO-RS with query: %s", query)

        search_filters, fields = query.get_search_filters_and_fields()

        level = search_filters.pop("QueryRetrieveLevel", "")
        if not level:
            raise DicomError("Missing QueryRetrieveLevel.")

        if not self.server.dicomweb_qido_support:
            raise DicomError("DICOMweb QIDO-RS is not supported by the server.")

        assert self.dicomweb_client

        try:
            if level == "STUDY":
                results = self.dicomweb_client.search_for_studies(
                    fields=fields, search_filters=search_filters, limit=limit_results
                )
            elif level == "SERIES":
                study_uid = search_filters.pop("StudyInstanceUID", None)
                results = self.dicomweb_client.search_for_series(
                    study_uid, fields=fields, search_filters=search_filters, limit=limit_results
                )
            elif level == "IMAGE":
                study_uid = search_filters.pop("StudyInstanceUID", None)
                series_uid = search_filters.pop("SeriesInstanceUID", None)
                results = self.dicomweb_client.search_for_instances(
                    study_uid,
                    series_uid,
                    fields=fields,
                    search_filters=search_filters,
                    limit=limit_results,
                )
            else:
                raise ValueError(f"Invalid QueryRetrieveLevel: {level}")

            return [ResultDataset(Dataset.from_json(result)) for result in results]
        except HTTPError as err:
            _handle_dicomweb_error(err, "QIDO-RS")

    @retry_dicomweb_retrieve
    @connect_to_server()
    def send_wado_rs(self, query: QueryDataset) -> Generator[Dataset]:
        logger.debug("Sending WADO-RS with query: %s", query)

        query_dict = query.dictify()

        level = query_dict.pop("QueryRetrieveLevel", "")
        if not level:
            raise DicomError("Missing QueryRetrieveLevel.")

        if not self.server.dicomweb_wado_support:
            raise DicomError("DICOMweb WADO-RS is not supported by the server.")

        assert self.dicomweb_client

        try:
            if level == "STUDY":
                study_uid = query_dict.pop("StudyInstanceUID", "")
                if not study_uid:
                    raise DicomError("Missing StudyInstanceUID for WADO-RS on study level.")
                yield from self.dicomweb_client.iter_study(study_uid)
            elif level == "SERIES":
                study_uid = query_dict.pop("StudyInstanceUID", "")
                series_uid = query_dict.pop("SeriesInstanceUID", "")
                if not study_uid:
                    raise DicomError("Missing StudyInstanceUID for WADO-RS on series level.")
                if not series_uid:
                    raise DicomError("Missing SeriesInstanceUID for WADO-RS on series level.")
                yield from self.dicomweb_client.iter_series(study_uid, series_uid)
            elif level == "IMAGE":
                study_uid = query_dict.pop("StudyInstanceUID", "")
                series_uid = query_dict.pop("SeriesInstanceUID", "")
                sop_instance_uid = query_dict.pop("SOPInstanceUID", "")
                if not study_uid:
                    raise DicomError("Missing StudyInstanceUID for WADO-RS on image level.")
                if not series_uid:
                    raise DicomError("Missing SeriesInstanceUID for WADO-RS on image level.")
                if not sop_instance_uid:
                    raise DicomError("Missing SOPInstanceUID for WADO-RS on image level.")
                yield self.dicomweb_client.retrieve_instance(
                    study_uid, series_uid, sop_instance_uid
                )
            else:
                raise DicomError(f"Invalid QueryRetrieveLevel: {level}")
        except HTTPError as err:
            _handle_dicomweb_error(err, "WADO-RS")

    @retry_dicomweb_store
    @connect_to_server(timeout=STORE_TIMEOUT)
    def send_stow_rs(
        self,
        resource: PathLike | list[Dataset],
        modifier: Modifier | None = None,
    ):
        retriable_failures: list[str] = []

        def _send_dataset(ds: Dataset) -> None:
            # Allow to manipulate the dataset by an optional modifier function
            if modifier:
                modifier(ds)

            assert self.dicomweb_client

            try:
                self.dicomweb_client.store_instances([ds])
            except HTTPError as err:
                assert err.response is not None
                status_code = err.response.status_code
                if is_retriable_http_status(status_code):
                    retriable_failures.append(ds.SOPInstanceUID)
                else:
                    _handle_dicomweb_error(err, "STOW-RS")
            except requests.exceptions.SSLError:
                raise  # An invalid certificate is a permanent error, but also a ConnectionError
            except (requests.ConnectionError, requests.Timeout) as err:
                # Do not try the remaining images as each of them could run into the timeout
                raise RetriableDicomError(
                    f"STOW-RS of SOP instance {ds.SOPInstanceUID} failed: {err}"
                ) from err

        if not self.server.dicomweb_stow_support:
            raise DicomError("DICOMweb STOW-RS is not supported by the server.")

        # DICOMwebClient sends larger images with a generator that is already exhausted when it
        # retries the request, so that it would send an empty body. We retry on our own anyway.
        assert self.dicomweb_client
        self.dicomweb_client.set_http_retry_params(retry=False)

        if isinstance(resource, list):  # resource is a list of datasets
            logger.debug("Sending STOW of %d datasets.", len(resource))

            for ds in resource:
                logger.debug("Sending C-STORE of SOP instance %s.", str(ds.SOPInstanceUID))
                _send_dataset(ds)
        else:  # resource is a path to a folder
            folder = Path(resource)
            if not folder.is_dir():
                raise DicomError(f"Resource is not a valid folder: {resource}")

            logger.debug("Sending STOW of folder: %s", folder.absolute())

            invalid_dicoms: list[PathLike] = []
            for path in folder.rglob("*"):
                if not path.is_file():
                    continue

                try:
                    ds = read_dataset(path)
                except InvalidDicomError as err:
                    logger.error("Failed to read DICOM file %s: %s", path, err)
                    invalid_dicoms.append(path)
                    continue  # We try to handle the rest of the images and raise the error later

                _send_dataset(ds)

            if invalid_dicoms:
                raise DicomError(
                    f"{len(invalid_dicoms)} DICOM file{'s' if len(invalid_dicoms) > 1 else ''} "
                    " could not be read for STOW-RS."
                )

        if retriable_failures:
            plural = len(retriable_failures) > 1
            raise RetriableDicomError(
                f"{len(retriable_failures)} STOW-RS operation{'s' if plural else ''} failed."
            )


def _handle_dicomweb_error(err: HTTPError, op: str) -> NoReturn:
    """Handle DICOMweb HTTPError by converting to appropriate exception type.

    Args:
        err: The HTTPError that occurred
        op: Operation name (QIDO-RS, WADO-RS, STOW-RS) for error messages

    Raises:
        RetriableDicomError: If the error is transient and should be retried
        HTTPError: If the error is permanent and should not be retried
    """
    assert err.response is not None
    status_code = err.response.status_code
    status_phrase = HTTPStatus(status_code).phrase
    if is_retriable_http_status(status_code):
        raise RetriableDicomError(
            f"DICOMweb {op} request failed: {status_phrase} [{status_code}]."
        ) from err
    else:
        logger.exception(
            f"DICOMweb {op} request failed critically: {status_phrase} [{status_code}]."
        )
        raise err
