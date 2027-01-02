import inspect
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from functools import wraps
from os import PathLike
from pathlib import Path
from typing import Literal

from django.conf import settings
from pydicom import Dataset
from pydicom.errors import InvalidDicomError
from pydicom.uid import (
    UID,
    DeflatedExplicitVRLittleEndian,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
)
from pynetdicom import debug_logger
from pynetdicom._globals import (
    STATUS_FAILURE,
    STATUS_PENDING,
    STATUS_SUCCESS,
    STATUS_WARNING,
)
from pynetdicom.ae import ApplicationEntity as AE
from pynetdicom.association import Association
from pynetdicom.events import EVT_C_STORE, Event
from pynetdicom.presentation import (
    BasicWorklistManagementPresentationContexts,
    PresentationContext,
    QueryRetrievePresentationContexts,
    UnifiedProcedurePresentationContexts,
    build_role,
)
from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelFind,  # pyright: ignore
    PatientRootQueryRetrieveInformationModelGet,  # pyright: ignore
    PatientRootQueryRetrieveInformationModelMove,  # pyright: ignore
    StudyRootQueryRetrieveInformationModelFind,  # pyright: ignore
    StudyRootQueryRetrieveInformationModelGet,  # pyright: ignore
    StudyRootQueryRetrieveInformationModelMove,  # pyright: ignore
)
from pynetdicom.status import code_to_category

from ..errors import (
    AssociationLostError,
    DicomError,
    FormatNotAcceptedError,
    OperationAbortedError,
    RetriableDicomError,
    SopClassNotAcceptedError,
)
from ..models import DicomServer
from ..types import DicomLogEntry
from ..utils.dicom_dataset import QueryDataset, ResultDataset
from ..utils.dicom_utils import has_wildcards, read_dataset
from ..utils.presentation_contexts import (
    MAX_PRESENTATION_CONTEXTS,
    StoragePresentationContexts,
    UncompressedStoragePresentationContexts,
)
from ..utils.retry_config import (
    retry_dimse_connect,
    retry_dimse_find,
    retry_dimse_retrieve,
    retry_dimse_store,
)

logger = logging.getLogger(__name__)

DimseService = Literal["C-FIND", "C-GET", "C-MOVE", "C-STORE"]

Modifier = Callable[[Dataset], None]

# pynetdicom converts between these when it sends a dataset
CONVERTIBLE_TRANSFER_SYNTAXES = (
    ImplicitVRLittleEndian,
    ExplicitVRLittleEndian,
    DeflatedExplicitVRLittleEndian,
)

# Why a server rejected a presentation context (PS3.8, table 9-18)
ABSTRACT_SYNTAX_NOT_SUPPORTED = 0x03


def connect_to_server(service: DimseService):
    """Handles the DIMSE association lifecycle based on `auto_connect` and `auto_close`.

    TODO: Think about using a context manager instead of a decorator.
    """

    def decorator(func):
        @wraps(func)
        def gen_wrapper(self: "DimseConnector", *args, **kwargs):
            self.raise_if_aborted()
            opened_connection = False

            is_connected = self.assoc and self.assoc.is_alive()
            if is_connected and self._current_service != service:
                self.close_connection()
                is_connected = False
            if self.auto_connect and not is_connected:
                self.open_connection(service)
                opened_connection = True

            try:
                # It may have been aborted while the connection was opened
                self.raise_if_aborted()
                yield from func(self, *args, **kwargs)
            except GeneratorExit:
                # Generator abandoned mid-stream — DIMSE responses are still
                # pending so we must abort to avoid corrupting the association.
                # This should not happen in normal operation; callers should
                # fully consume the generator (e.g. via list()).
                logger.warning(
                    "DIMSE generator abandoned mid-stream for %s on %s. "
                    "Aborting association. Caller should fully consume the generator.",
                    service,
                    self.server.ae_title,
                )
                self.abort_connection()
                return
            except Exception as err:
                self.abort_connection()
                self.raise_if_aborted(cause=err)
                raise err
            finally:
                if opened_connection and self.auto_close and self.assoc:
                    self.close_connection()

        @wraps(func)
        def func_wrapper(self: "DimseConnector", *args, **kwargs):
            self.raise_if_aborted()
            opened_connection = False

            is_connected = self.assoc and self.assoc.is_alive()
            if is_connected and self._current_service != service:
                self.close_connection()
                is_connected = False
            if self.auto_connect and not is_connected:
                self.open_connection(service)
                opened_connection = True

            try:
                # It may have been aborted while the connection was opened
                self.raise_if_aborted()
                result = func(self, *args, **kwargs)
            except Exception as err:
                self.abort_connection()
                self.raise_if_aborted(cause=err)
                raise err

            if opened_connection and self.auto_close and self.assoc:
                self.close_connection()
                opened_connection = False

            return result

        return gen_wrapper if inspect.isgeneratorfunction(func) else func_wrapper

    return decorator


class DimseConnector:
    assoc: Association | None = None

    def __init__(
        self,
        server: DicomServer,
        auto_connect: bool = True,
        auto_close: bool = True,
        acse_timeout: int | None = 60,
        connection_timeout: int | None = None,
        dimse_timeout: int | None = 60,
        network_timeout: int | None = 120,
    ) -> None:
        self.server = server
        self.auto_connect = auto_connect
        self.auto_close = auto_close
        self.acse_timeout = acse_timeout
        self.connection_timeout = connection_timeout
        self.dimse_timeout = dimse_timeout
        self.network_timeout = network_timeout
        self.logs: list[DicomLogEntry] = []
        self._current_service: DimseService | None = None
        self.aborted = threading.Event()
        # The SOP class and transfer syntax of the compressed images to send. There are seldom
        # more than a few, so that forgetting the oldest hardly ever costs another association.
        self._compressed_formats: deque[tuple[UID, UID]] = deque(
            maxlen=MAX_PRESENTATION_CONTEXTS - len(UncompressedStoragePresentationContexts)
        )

        if settings.ENABLE_DICOM_DEBUG_LOGGER:
            debug_logger()  # Debug mode of pynetdicom

    def open_connection(self, service: DimseService):
        if self.assoc:
            if not self.assoc.is_alive():
                # Association died (PACS dropped it, timeout, etc.) —
                # clean up the stale reference so we can reconnect.
                logger.debug("Cleaning up dead association to %s.", self.server.ae_title)
                self.assoc = None
                self._current_service = None
            else:
                raise AssertionError("A former connection was not closed properly.")

        logger.debug("Opening connection to DICOM server %s.", self.server.ae_title)

        # Call _associate which is decorated with @retry_dimse_connect
        # Stamina will handle retries automatically (5 attempts with exponential backoff)
        self._associate(service)
        self._current_service = service

    @retry_dimse_connect
    def _associate(self, service: DimseService):
        self.raise_if_aborted()

        ae = AE(settings.CALLING_AE_TITLE)

        # Speed up by reducing the number of required DIMSE messages
        # https://pydicom.github.io/pynetdicom/stable/examples/storage.html#storage-scp
        ae.maximum_pdu_size = 0

        # We only use the timeouts if set, otherwise we leave the default timeouts
        # https://github.com/pydicom/pynetdicom/blob/4972781323e4f726e99ed03cf6ddce786f90f486/pynetdicom/ae.py#L96
        if self.acse_timeout is not None:
            ae.acse_timeout = self.acse_timeout
        if self.connection_timeout is not None:
            ae.connection_timeout = self.connection_timeout
        if self.dimse_timeout is not None:
            ae.dimse_timeout = self.dimse_timeout
        if self.network_timeout is not None:
            ae.network_timeout = self.network_timeout

        # Setup the contexts
        # (inspired by https://github.com/pydicom/pynetdicom/blob/master/pynetdicom/apps)
        ext_neg = []
        if service == "C-FIND":
            ae.requested_contexts = (
                QueryRetrievePresentationContexts
                + BasicWorklistManagementPresentationContexts
                + UnifiedProcedurePresentationContexts
            )
        elif service == "C-GET":
            # The maximum requested contexts is 128. StoragePresentationContexts currently
            # contains 120 storage contexts. So even with the query/retrieve contexts added we
            # should have no problem.
            ae.add_requested_context(PatientRootQueryRetrieveInformationModelGet)
            ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)
            for cx in StoragePresentationContexts:
                assert cx.abstract_syntax is not None
                ae.add_requested_context(cx.abstract_syntax, cx.transfer_syntax)
                ext_neg.append(build_role(cx.abstract_syntax, scp_role=True))
        elif service == "C-MOVE":
            ae.requested_contexts = QueryRetrievePresentationContexts
        elif service == "C-STORE":
            ae.requested_contexts = UncompressedStoragePresentationContexts
            for sop_class_uid, transfer_syntax_uid in self._compressed_formats:
                ae.add_requested_context(sop_class_uid, transfer_syntax_uid)
        else:
            raise DicomError(f"Invalid DIMSE service: {service}")

        self.assoc = ae.associate(
            self.server.host,
            self.server.port,
            ae_title=self.server.ae_title,
            ext_neg=ext_neg,
        )

        if not self.assoc.is_established:
            # pynetdicom aborts an association without any accepted context. When sending images,
            # the server may still accept the format of an image that wasn't offered yet.
            is_rejected = self.assoc.rejected_contexts and not self.assoc.accepted_contexts
            if service != "C-STORE" or not is_rejected:
                raise RetriableDicomError(f"Could not connect to {self.server}.")

        if service == "C-GET":
            rejected = []
            for cx in self.assoc.rejected_contexts:
                rejected.append(f"{cx.abstract_syntax}")
            if rejected:
                logger.warning(
                    "C-GET: %d presentation contexts rejected by SCP: %s",
                    len(rejected),
                    rejected,
                )
            accepted = [cx.abstract_syntax for cx in self.assoc.accepted_contexts]
            logger.debug("C-GET: %d presentation contexts accepted", len(accepted))

    def close_connection(self):
        logger.debug("Closing connection to DICOM server %s.", self.server.ae_title)

        assert self.assoc
        self.assoc.release()
        self.assoc = None
        self._current_service = None

    def abort_connection(self):
        if self.assoc:
            logger.debug("Aborting connection to DICOM server %s.", self.server.ae_title)
            self.assoc.abort()
            self.assoc = None
            self._current_service = None

    def abort(self) -> None:
        """Abort the running operation for good, also from another thread.

        It raises an OperationAbortedError instead of being retried, and so does every further
        operation of this connector.
        """
        self.aborted.set()
        # Only the thread of the operation resets self.assoc, as it may be using it right now
        if assoc := self.assoc:
            logger.debug("Aborting the operation on DICOM server %s.", self.server.ae_title)
            assoc.abort()
            # Ends the wait for the next response, which pynetdicom doesn't do on its own when
            # the association is aborted by another thread
            assoc.dimse.msg_queue.put((None, None))

    def raise_if_aborted(self, cause: Exception | None = None) -> None:
        if self.aborted.is_set() and not isinstance(cause, OperationAbortedError):
            raise OperationAbortedError(
                f"The operation on {self.server.ae_title} was aborted."
            ) from cause

    @retry_dimse_find
    @connect_to_server("C-FIND")
    def send_c_find(
        self, query: QueryDataset, limit_results: int | None = None, msg_id: int = 1
    ) -> Iterator[ResultDataset]:
        logger.debug("Sending C-FIND with query:\n%s", query)

        level: str | None = query.get("QueryRetrieveLevel")
        if not level:
            raise DicomError("Missing QueryRetrieveLevel for C-FIND query.")

        patient_id = query.get("PatientID", "")
        has_valid_patient_id = bool(patient_id) and not has_wildcards(patient_id)

        if self.server.study_root_find_support and level != "PATIENT":
            query_model = StudyRootQueryRetrieveInformationModelFind
        elif self.server.patient_root_find_support and (level == "PATIENT" or has_valid_patient_id):
            query_model = PatientRootQueryRetrieveInformationModelFind
        else:
            raise DicomError("No valid Query/Retrieve Information Model for C-FIND could be found.")

        assert self.assoc and self.assoc.is_alive()
        responses = self.assoc.send_c_find(query.dataset, query_model, msg_id)

        result_counter = 0
        for status, identifier in responses:
            if not status:
                raise AssociationLostError(
                    "Connection timed out, was aborted or received invalid response."
                )

            status_category = code_to_category(status.Status)
            if status_category == STATUS_SUCCESS:
                logger.debug("C-FIND completed successfully.")
                break

            elif status_category == STATUS_PENDING:
                if not identifier:
                    raise RetriableDicomError("Missing identifier for pending C-FIND.")

                yield ResultDataset(identifier)

                result_counter += 1
                if result_counter == limit_results:
                    self.abort_connection()
                    break

            else:
                raise RetriableDicomError(
                    f"Unexpected error during C-FIND [{status_category}]:\n{status}"
                )

    @retry_dimse_retrieve
    @connect_to_server("C-GET")
    def send_c_get(
        self,
        query: QueryDataset,
        store_handler: Callable[[Event, list[Exception]], int],
        store_errors: list[Exception],
        msg_id: int = 1,
    ) -> None:
        logger.debug("Sending C-GET with query:\n%s", query)

        # Transfer of only one study at a time is supported by ADIT
        patient_id = query.get("PatientID", "")
        has_patient_id = bool(patient_id) and not has_wildcards(patient_id)
        study_uid = query.get("StudyInstanceUID", "")
        has_study_uid = bool(study_uid) and not has_wildcards(study_uid)

        if self.server.study_root_get_support and has_study_uid:
            query_model = StudyRootQueryRetrieveInformationModelGet
        elif self.server.patient_root_get_support and has_patient_id and has_study_uid:
            query_model = PatientRootQueryRetrieveInformationModelGet
        else:
            raise DicomError(
                "No valid Query/Retrieve Information Model for C-GET could be selected."
            )

        assert self.assoc and self.assoc.is_alive()
        self.assoc.bind(EVT_C_STORE, store_handler, [store_errors])

        responses = self.assoc.send_c_get(query.dataset, query_model, msg_id)

        try:
            self._handle_get_and_move_responses(responses, "C-GET")
        except AssociationLostError:
            # The store handler aborts the association when it can't handle an image. Its
            # error is the cause then, and a retry would only fetch the same images again.
            if store_errors:
                raise store_errors[0]
            raise

    @retry_dimse_retrieve
    @connect_to_server("C-MOVE")
    def send_c_move(
        self,
        query: QueryDataset,
        dest_aet: str,
        msg_id: int = 1,
        last_activity: Callable[[], float] | None = None,
    ) -> int | None:
        """Send a C-MOVE and return how many images the PACS reports as sent, if it does."""
        return self._send_c_move(query, dest_aet, msg_id, last_activity)

    @connect_to_server("C-MOVE")
    def send_c_move_batch(
        self,
        queries: Iterable[QueryDataset],
        dest_aet: str,
        last_activity: Callable[[], float] | None = None,
    ) -> list[int | None]:
        """Send several C-MOVEs over one association without retrying them.

        A failing C-MOVE is only logged as long as the association survives it (e.g. a
        failure status for a single image), a lost association ends the batch. Returns how
        many images the PACS reports as sent for each C-MOVE sent, None for a failed one.
        """
        reported: list[int | None] = []
        for index, query in enumerate(queries):
            # Message IDs are 16 bit
            msg_id = index % 0xFFFF + 1
            try:
                reported.append(self._send_c_move(query, dest_aet, msg_id, last_activity))
            except DicomError as err:
                # After an A-ABORT or A-RELEASE of the peer the thread of the association may
                # still be alive for a moment, but it is no longer established.
                if isinstance(err, AssociationLostError) or not (
                    self.assoc and self.assoc.is_established
                ):
                    raise RetriableDicomError(
                        "Lost the association while sending C-MOVEs."
                    ) from err
                logger.warning("C-MOVE failed, continuing with the next one: %s", err)
                reported.append(None)
        return reported

    def _send_c_move(
        self,
        query: QueryDataset,
        dest_aet: str,
        msg_id: int,
        last_activity: Callable[[], float] | None,
    ) -> int | None:
        logger.debug("Sending C-MOVE with query:\n%s", query)

        # Transfer of only one study at a time is supported by ADIT
        patient_id = query.get("PatientID", "")
        has_patient_id = bool(patient_id) and not has_wildcards(patient_id)
        study_uid = query.get("StudyInstanceUID", "")
        has_study_uid = bool(study_uid) and not has_wildcards(study_uid)

        if self.server.study_root_move_support and has_study_uid:
            query_model = StudyRootQueryRetrieveInformationModelMove
        elif self.server.patient_root_move_support and has_patient_id and has_study_uid:
            query_model = PatientRootQueryRetrieveInformationModelMove
        else:
            raise DicomError(
                "No valid Query/Retrieve Information Model for C-MOVE could be selected."
            )

        if not (self.assoc and self.assoc.is_established):
            raise AssociationLostError("The association was lost before sending the C-MOVE.")
        responses = self.assoc.send_c_move(query.dataset, dest_aet, query_model, msg_id)

        if last_activity is None or self.dimse_timeout is None:
            return self._handle_get_and_move_responses(responses, "C-MOVE")

        # Pending responses are optional, so a PACS may send none while its images are
        # flowing. Instead of the DIMSE timeout, a guard aborts the C-MOVE once neither a
        # response nor any activity (e.g. a received image) came for that long.
        assoc = self.assoc
        last_response_at = [time.monotonic()]
        move_done = threading.Event()
        guard_fired = threading.Event()

        def stamped_responses() -> Iterator[tuple[Dataset, Dataset | None]]:
            for response in responses:
                last_response_at[0] = time.monotonic()
                yield response

        guard = threading.Thread(
            target=self._guard_c_move,
            args=(assoc, last_response_at, last_activity, move_done, guard_fired),
            name="c-move-guard",
            daemon=True,
        )
        assoc.dimse_timeout = None
        guard.start()
        try:
            return self._handle_get_and_move_responses(stamped_responses(), "C-MOVE")
        finally:
            move_done.set()
            guard.join()
            if guard_fired.is_set():
                # The final response may have come just as the guard fired. Its signal must not
                # abort the next C-MOVE on the association then.
                msg_queue = assoc.dimse.msg_queue
                with msg_queue.mutex, suppress(ValueError):
                    msg_queue.queue.remove((None, None))
            assoc.dimse_timeout = self.dimse_timeout

    def _guard_c_move(
        self,
        assoc: Association,
        last_response_at: list[float],
        last_activity: Callable[[], float],
        move_done: threading.Event,
        guard_fired: threading.Event,
    ) -> None:
        assert self.dimse_timeout is not None
        try:
            while not move_done.wait(0.1):
                if self.aborted.is_set():
                    logger.debug("Aborting the C-MOVE of %s.", self.server.ae_title)
                    break

                idle_time = time.monotonic() - max(last_response_at[0], last_activity())
                if idle_time > self.dimse_timeout:
                    logger.warning(
                        "No C-MOVE response and no image from %s for %d s, aborting the C-MOVE.",
                        self.server.ae_title,
                        self.dimse_timeout,
                    )
                    break
            else:
                return
        except Exception:
            logger.exception("Watching the C-MOVE of %s failed, aborting it.", self.server.ae_title)

        # What an expired DIMSE timeout delivers: pynetdicom ends the wait for the next response
        # and aborts the association. During a C-MOVE only that wait reads the queue.
        guard_fired.set()
        assoc.dimse.msg_queue.put((None, None))

    def send_c_store(
        self, resource: PathLike | list[Dataset], modifier: Modifier | None = None, msg_id: int = 1
    ) -> None:
        if isinstance(resource, list):
            # Saves opening another association for them later
            for ds in resource:
                if image_format := self._get_format(ds):
                    self._remember_compressed_format(image_format)

        self._send_c_store(resource, modifier, msg_id)

    def _get_format(self, ds: Dataset) -> tuple[UID, UID] | None:
        """Get the SOP class and transfer syntax, or None if one is missing or invalid.

        Without a valid format only sending this image fails. If it was offered, no association
        could be opened anymore.
        """
        sop_class_uid = ds.get("SOPClassUID")
        transfer_syntax_uid = getattr(ds, "file_meta", Dataset()).get("TransferSyntaxUID")
        for uid in (sop_class_uid, transfer_syntax_uid):
            # An empty UID in a file is read as str, not as UID
            if not isinstance(uid, UID) or not uid.is_valid:
                return None
        return sop_class_uid, transfer_syntax_uid

    def _remember_compressed_format(self, image_format: tuple[UID, UID]) -> None:
        """Offer the format of a compressed image in the next association."""
        _, transfer_syntax_uid = image_format
        if (
            transfer_syntax_uid not in CONVERTIBLE_TRANSFER_SYNTAXES
            and image_format not in self._compressed_formats
        ):
            self._compressed_formats.append(image_format)

    def _ensure_format_is_accepted(self, ds: Dataset) -> None:
        """Open another association if the current one doesn't offer the format of the image."""
        image_format = self._get_format(ds)
        if image_format is None:
            return

        self._remember_compressed_format(image_format)
        sop_class_uid, transfer_syntax_uid = image_format
        is_convertible = transfer_syntax_uid in CONVERTIBLE_TRANSFER_SYNTAXES
        usable = CONVERTIBLE_TRANSFER_SYNTAXES if is_convertible else (transfer_syntax_uid,)

        def is_in(contexts: list[PresentationContext]) -> bool:
            return any(
                cx.abstract_syntax == sop_class_uid
                and any(uid in usable for uid in cx.transfer_syntax)
                for cx in contexts
            )

        assert self.assoc
        if not is_in(self.assoc.requestor.requested_contexts):
            if is_convertible:
                return  # We don't offer this SOP class, so the server didn't reject it

            self.close_connection()
            self.open_connection("C-STORE")
            # It may have been aborted while the connection was opened
            self.raise_if_aborted()

        if is_in(self.assoc.accepted_contexts):
            return

        contexts = self.assoc.accepted_contexts + self.assoc.rejected_contexts
        results = {cx.result for cx in contexts if cx.abstract_syntax == sop_class_uid}
        if results == {ABSTRACT_SYNTAX_NOT_SUPPORTED}:
            raise SopClassNotAcceptedError(f"{self.server} does not accept {sop_class_uid.name}.")
        raise FormatNotAcceptedError(
            f"{self.server} does not accept {sop_class_uid.name} "
            f"with the transfer syntax {transfer_syntax_uid.name}."
        )

    @retry_dimse_store
    @connect_to_server("C-STORE")
    def _send_c_store(
        self, resource: PathLike | list[Dataset], modifier: Modifier | None, msg_id: int
    ) -> None:
        warnings: list[str] = []
        failures: list[str] = []

        def _send_dataset(ds: Dataset) -> None:
            # Allow to manipulate the dataset by an optional modifier function
            if modifier:
                modifier(ds)

            self._ensure_format_is_accepted(ds)
            assert self.assoc
            if not self.assoc.accepted_contexts:
                raise FormatNotAcceptedError(
                    f"{self.server} does not accept any of the offered image formats."
                )
            assert self.assoc.is_alive()
            status = self.assoc.send_c_store(ds, msg_id)

            if not status:
                raise AssociationLostError(
                    "Connection timed out, was aborted or received invalid response."
                )
            else:
                status_category = code_to_category(status.Status)
                if status_category == STATUS_WARNING:
                    warnings.append(ds.StudyInstanceUID)
                    logger.warning(f"Warning during C-STORE [{status_category}]:\n{status}")
                elif status_category != STATUS_SUCCESS:
                    failures.append(ds.StudyInstanceUID)
                    logger.error(f"Unexpected error during C-STORE [{status_category}]:\n{status}")

        if not self.server.store_scp_support:
            raise DicomError("C-STORE operation not supported by server.")

        if isinstance(resource, list):  # resource is a list of datasets
            logger.debug("Sending C-STORE of %d datasets.", len(resource))

            for ds in resource:
                logger.debug("Sending C-STORE of SOP instance %s.", str(ds.SOPInstanceUID))
                _send_dataset(ds)
        else:  # resource is a folder
            folder = Path(resource)
            if not folder.is_dir():
                raise DicomError(f"Resource is not a valid folder: {resource}.")

            logger.debug("Sending C-STORE of folder: %s", folder.absolute())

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
                    " could not be read for C-STORE."
                )

        if warnings:
            # TODO: Maybe raise a warning or somehow else inform that the task has warnings
            pass

        if failures:
            plural = len(failures) > 1
            raise RetriableDicomError(
                f"{len(failures)} C-STORE operation{'s' if plural else ''} failed."
            )

    def _handle_get_and_move_responses(
        self, responses: Iterator[tuple[Dataset, Dataset | None]], op: Literal["C-GET", "C-MOVE"]
    ) -> int | None:
        """Handle the responses and return how many images the PACS reports as sent.

        That is the completed and warning sub-operations of the final response. As those are
        optional there, else the ones of the last Pending response plus its remaining ones,
        and None if the PACS reports neither. A response without any sub-operation, as a busy
        PACS sends, reports nothing either.
        """
        reported: int | None = None
        for status, identifier in responses:
            if not status:
                raise AssociationLostError(
                    "Connection timed out, was aborted or received invalid response."
                )

            status_category = code_to_category(status.Status)

            # Optional operation primitive parameters
            # https://pydicom.github.io/pynetdicom/dev/reference/generated/pynetdicom.dimse_primitives.C_GET.html
            # https://pydicom.github.io/pynetdicom/dev/reference/generated/pynetdicom.dimse_primitives.C_MOVE.html
            completed_suboperations: int | None = status.get("NumberOfCompletedSuboperations")
            failed_suboperations: int | None = status.get("NumberOfFailedSuboperations")
            warning_suboperations: int | None = status.get("NumberOfWarningSuboperations")

            if completed_suboperations is not None:
                remaining = (
                    status.get("NumberOfRemainingSuboperations") or 0
                    if status_category == STATUS_PENDING
                    else 0
                )
                count = completed_suboperations + (warning_suboperations or 0) + remaining
                if count or failed_suboperations:
                    reported = count

            logger.debug(f"Received {op} status response [{status_category}]:\n{status}")

            if status_category in [STATUS_SUCCESS, STATUS_WARNING]:
                if failed_suboperations or warning_suboperations:
                    # On some PACS (GE and Synapse) we get a SUCCESS response even when all
                    # sub-operations failed.
                    # https://github.com/pydicom/pynetdicom/issues/552
                    if failed_suboperations and not completed_suboperations:
                        raise RetriableDicomError("All sub-operations failed.")

                    if failed_suboperations and completed_suboperations:
                        message = f"{failed_suboperations} sub-operations failed:\n{status}"
                        self.logs.append(
                            {
                                "level": "Warning",
                                "title": "Some failed sub-operations",
                                "message": message,
                            }
                        )
                        logger.warning(message)

                    if warning_suboperations:
                        message = f"{warning_suboperations} sub-operations with warnings."
                        self.logs.append(
                            {
                                "level": "Warning",
                                "title": "Sub-operations with warnings",
                                "message": message,
                            }
                        )
                        logger.warning(message)
                else:
                    if status_category == STATUS_WARNING:
                        message = f"Unknown warning:\n{status}"
                        self.logs.append(
                            {
                                "level": "Warning",
                                "title": "Unexpected warnings",
                                "message": message,
                            }
                        )
                        logger.warning(message)

                    # Log "silent empty" responses: PACS returns Success with
                    # 0 completed, 0 failed, 0 warning.  This happens on IMPAX
                    # when it is overwhelmed by rapid-fire association requests.
                    # We don't raise here — the caller handles retry to avoid
                    # aborting the entire task.
                    if (
                        status_category == STATUS_SUCCESS
                        and completed_suboperations == 0
                        and not failed_suboperations
                        and not warning_suboperations
                    ):
                        logger.warning(
                            "%s returned success with 0 sub-operations — PACS may be busy.",
                            op,
                        )

            if status_category == STATUS_FAILURE:
                if identifier:
                    failed_image_uids = identifier.get("FailedSOPInstanceUIDList", [])
                    if failed_image_uids:
                        if isinstance(failed_image_uids, str):
                            failed_image_uids = [failed_image_uids]
                        logger.error(
                            "Erroneous images (SOPInstanceUID): %s", ", ".join(failed_image_uids)
                        )
                        raise RetriableDicomError(
                            f"Failed to transfer several images with {op} [{status_category}]:\n"
                            f"{status}"
                        )
                raise RetriableDicomError(
                    f"Unexpected error during {op} [{status_category}]:\n{status}"
                )

        return reported
