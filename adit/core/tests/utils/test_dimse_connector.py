"""Tests for DimseConnector retry behavior and connection management."""

import tempfile
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
import stamina
from django.conf import settings
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.encaps import encapsulate
from pydicom.uid import (
    UID,
    CTImageStorage,
    DeflatedExplicitVRLittleEndian,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    JPEG2000Lossless,
    JPEGBaseline8Bit,
    JPEGLosslessSV1,
    MRImageStorage,
    RLELossless,
    SecondaryCaptureImageStorage,
    UltrasoundImageStorage,
)
from pynetdicom import AE, ALL_TRANSFER_SYNTAXES, evt
from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelMove  # type: ignore
from pynetdicom.status import Status
from pynetdicom.transport import ThreadedAssociationServer

from adit.core.errors import (
    AssociationLostError,
    DicomError,
    FormatNotAcceptedError,
    OperationAbortedError,
    RetriableDicomError,
    SopClassNotAcceptedError,
)
from adit.core.factories import DicomMoveServerFactory, DicomServerFactory
from adit.core.utils.dicom_dataset import QueryDataset
from adit.core.utils.dicom_utils import read_dataset
from adit.core.utils.dimse_connector import DimseConnector
from adit.core.utils.testing_helpers import DicomTestHelper, create_association_mock


def _status(code: int, **kwargs) -> Dataset:
    ds = Dataset()
    ds.Status = code
    for key, value in kwargs.items():
        setattr(ds, key, value)
    return ds


@pytest.mark.django_db
class TestDimseConnectorRetry:
    """Test retry behavior and connection cleanup in DimseConnector."""

    @patch("adit.core.utils.retry_config.settings.ENABLE_STAMINA_RETRY", True)
    def test_abort_connection_resets_assoc_allowing_retry(self, mocker):
        """Test that abort_connection resets self.assoc allowing retries to work.

        This test verifies the fix where:
        1. First attempt fails and calls abort_connection()
        2. abort_connection() aborts the connection AND sets self.assoc = None
        3. Retry attempt successfully opens a new connection
        4. Operation succeeds on retry
        """
        # Arrange
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=True)

        # Track association creation attempts
        association_mocks = []

        # Track which attempt we're on
        call_count = 0

        def side_effect_c_get(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First call fails - this will trigger abort_connection
                raise RetriableDicomError("Simulated network failure")
            else:
                # Subsequent calls succeed
                return DicomTestHelper.create_successful_c_get_response()

        def create_new_association(*_args, **_kwargs):
            association_mock = create_association_mock()

            # Make is_alive() return False after abort() is called
            def abort_side_effect():
                association_mock.is_alive.return_value = False

            association_mock.abort.side_effect = abort_side_effect
            association_mock.is_alive.return_value = True  # Initially alive

            # Set the send_c_get side effect
            association_mock.send_c_get.side_effect = side_effect_c_get

            association_mocks.append(association_mock)
            return association_mock

        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        associate_mock.side_effect = create_new_association

        # Create a query that will trigger C-GET
        query = QueryDataset.create(
            PatientID="12345",
            StudyInstanceUID="1.2.3.4.5",
        )

        # Mock store handler
        store_handler = MagicMock()
        store_errors = []

        # Act
        # With the fix, retry should work properly
        connector.send_c_get(query, store_handler, store_errors)

        # Assert
        # Should have 2 association attempts (initial + retry)
        assert len(association_mocks) == 2
        # First association aborted
        assert association_mocks[0].abort.called
        # Second association succeeded and was released
        assert association_mocks[1].release.called
        # Final state should have no connection
        assert connector.assoc is None
        # Operation should have succeeded on retry
        assert call_count == 2

    @patch("adit.core.utils.retry_config.settings.ENABLE_STAMINA_RETRY", True)
    def test_close_connection_properly_resets_assoc(self, mocker):
        """Test that close_connection properly resets self.assoc to None.

        This test verifies that the normal close path works correctly.
        It should pass even before the bug fix.
        """
        # Arrange
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=True)

        # Mock the AE.associate to return a mock association
        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        association_mock = create_association_mock()
        associate_mock.return_value = association_mock

        # Create a query
        query = QueryDataset.create(
            PatientID="12345",
            StudyInstanceUID="1.2.3.4.5",
        )

        # Mock send_c_get to succeed
        association_mock.send_c_get.return_value = (
            DicomTestHelper.create_successful_c_get_response()
        )

        # Mock store handler
        store_handler = MagicMock()
        store_errors = []

        # Act
        connector.send_c_get(query, store_handler, store_errors)

        # Assert
        # After successful operation with auto_connect, connection should be closed
        # and self.assoc should be None
        assert connector.assoc is None
        assert association_mock.release.called

    def _c_get_aborted_by_store_handler(self, mocker, fail_image: bool) -> MagicMock:
        """A C-GET whose association is aborted, by the store handler if `fail_image`."""
        association_mock = create_association_mock()
        mocker.patch("adit.core.utils.dimse_connector.AE.associate", return_value=association_mock)

        def send_c_get(*_args, **_kwargs):
            if fail_image:
                # What the store handler of DicomOperator does with an image it can't handle
                store_errors = association_mock.bind.call_args.args[2][0]
                store_errors.append(DicomError("Failed to handle image '1.2.3'."))
            # pynetdicom answers with an empty status once the association is aborted
            return iter([(Dataset(), None)])

        association_mock.send_c_get.side_effect = send_c_get
        return association_mock

    def test_c_get_raises_the_store_error_without_retrying(self, mocker):
        association_mock = self._c_get_aborted_by_store_handler(mocker, fail_image=True)
        connector = DimseConnector(DicomServerFactory.create(), auto_connect=True)
        query = QueryDataset.create(PatientID="12345", StudyInstanceUID="1.2.3.4.5")

        with stamina.set_testing(True, attempts=5):
            with pytest.raises(DicomError, match="Failed to handle image") as error:
                connector.send_c_get(query, MagicMock(), [])

        assert not isinstance(error.value, RetriableDicomError)
        assert association_mock.send_c_get.call_count == 1

    def test_c_get_retries_a_lost_association(self, mocker):
        association_mock = self._c_get_aborted_by_store_handler(mocker, fail_image=False)
        connector = DimseConnector(DicomServerFactory.create(), auto_connect=True)
        query = QueryDataset.create(PatientID="12345", StudyInstanceUID="1.2.3.4.5")

        with stamina.set_testing(True, attempts=5):
            with pytest.raises(AssociationLostError):
                connector.send_c_get(query, MagicMock(), [])

        assert association_mock.send_c_get.call_count == 5


@pytest.mark.django_db
class TestDimseConnectorConnectionLifecycle:
    """Test connection lifecycle management."""

    def test_open_connection_fails_if_previous_not_closed(self):
        """Test that open_connection raises AssertionError if self.assoc is not None."""
        # Arrange
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=False)

        # Manually set assoc to simulate a connection that wasn't closed
        connector.assoc = MagicMock()

        # Act & Assert
        with pytest.raises(AssertionError, match="A former connection was not closed properly"):
            connector.open_connection("C-FIND")

    def test_abort_connection_with_no_connection(self):
        """Test that abort_connection handles case when there's no active connection."""
        # Arrange
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=False)

        # Act - Should not raise any error
        connector.abort_connection()

        # Assert
        assert connector.assoc is None

    def test_service_switch_closes_and_reopens_connection(self, mocker):
        """Test that switching services (e.g. C-FIND -> C-GET) closes the old connection
        and opens a new one with the correct presentation contexts."""
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=True)

        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")

        # First association for C-FIND
        find_assoc = create_association_mock()
        find_assoc.is_alive.return_value = True
        find_assoc.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
            [{"PatientID": "12345", "QueryRetrieveLevel": "STUDY"}]
        )

        # Second association for C-GET
        get_assoc = create_association_mock()
        get_assoc.is_alive.return_value = True
        get_assoc.send_c_get.return_value = DicomTestHelper.create_successful_c_get_response()

        associate_mock.side_effect = [find_assoc, get_assoc]

        # Act: perform a C-FIND
        query = QueryDataset.create(
            PatientID="12345",
            StudyInstanceUID="1.2.3.4.5",
            QueryRetrieveLevel="STUDY",
        )
        list(connector.send_c_find(query))

        # After C-FIND with auto_close, connection is closed
        assert connector.assoc is None

        # Now open a persistent connection for C-FIND, then switch to C-GET
        connector.auto_close = False

        # Reset the mock for the persistent connections
        find_assoc2 = create_association_mock()
        find_assoc2.is_alive.return_value = True
        find_assoc2.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
            [{"PatientID": "12345", "QueryRetrieveLevel": "STUDY"}]
        )

        get_assoc2 = create_association_mock()
        get_assoc2.is_alive.return_value = True
        get_assoc2.send_c_get.return_value = DicomTestHelper.create_successful_c_get_response()

        associate_mock.side_effect = [find_assoc2, get_assoc2]

        # C-FIND with auto_close=False keeps connection open
        list(connector.send_c_find(query))
        assert connector.assoc is find_assoc2
        assert connector._current_service == "C-FIND"

        # C-GET should close the C-FIND connection and open a new one
        store_handler = MagicMock()
        store_errors = []
        connector.send_c_get(query, store_handler, store_errors)

        # The C-FIND association should have been released (closed)
        assert find_assoc2.release.called
        # The connector should now be on the C-GET association
        assert connector.assoc is get_assoc2
        assert connector._current_service == "C-GET"


@pytest.mark.django_db
class TestHandleGetAndMoveResponses:
    """Directly exercise the C-GET/C-MOVE response handling state machine."""

    def _connector(self) -> DimseConnector:
        return DimseConnector(DicomServerFactory.create(), auto_connect=False)

    def test_success_with_completed_suboperations(self):
        connector = self._connector()
        responses = iter([(_status(Status.SUCCESS, NumberOfCompletedSuboperations=3), None)])
        # Should not raise and should not log warnings
        connector._handle_get_and_move_responses(responses, "C-GET")
        assert connector.logs == []

    def test_all_suboperations_failed_raises(self):
        connector = self._connector()
        responses = iter(
            [
                (
                    _status(
                        Status.SUCCESS,
                        NumberOfCompletedSuboperations=0,
                        NumberOfFailedSuboperations=5,
                    ),
                    None,
                )
            ]
        )
        with pytest.raises(RetriableDicomError, match="All sub-operations failed"):
            connector._handle_get_and_move_responses(responses, "C-MOVE")

    def test_partial_failure_logs_warning(self):
        connector = self._connector()
        responses = iter(
            [
                (
                    _status(
                        Status.SUCCESS,
                        NumberOfCompletedSuboperations=3,
                        NumberOfFailedSuboperations=2,
                    ),
                    None,
                )
            ]
        )
        connector._handle_get_and_move_responses(responses, "C-GET")
        assert any("failed sub-operations" in log["title"].lower() for log in connector.logs)

    def test_warning_suboperations_logged(self):
        connector = self._connector()
        responses = iter(
            [
                (
                    _status(
                        Status.SUCCESS,
                        NumberOfCompletedSuboperations=3,
                        NumberOfWarningSuboperations=1,
                    ),
                    None,
                )
            ]
        )
        connector._handle_get_and_move_responses(responses, "C-GET")
        assert any("warning" in log["title"].lower() for log in connector.logs)

    def test_unknown_warning_status_logged(self):
        connector = self._connector()
        # WARNING category with no suboperation counts -> "Unexpected warnings"
        responses = iter([(_status(0xB000), None)])
        connector._handle_get_and_move_responses(responses, "C-MOVE")
        assert any("unexpected warnings" in log["title"].lower() for log in connector.logs)

    def test_silent_empty_success_does_not_raise(self):
        connector = self._connector()
        responses = iter(
            [
                (
                    _status(
                        Status.SUCCESS,
                        NumberOfCompletedSuboperations=0,
                        NumberOfFailedSuboperations=0,
                        NumberOfWarningSuboperations=0,
                    ),
                    None,
                )
            ]
        )
        # Should not raise (caller handles retry of silent-empty responses)
        connector._handle_get_and_move_responses(responses, "C-GET")

    def test_failure_with_failed_image_uids_raises(self):
        connector = self._connector()
        identifier = Dataset()
        identifier.FailedSOPInstanceUIDList = ["1.2.3", "1.2.4"]
        # 0xA700 ("Out of resources") maps to the STATUS_FAILURE category
        responses = iter([(_status(0xA700), identifier)])
        with pytest.raises(RetriableDicomError, match="Failed to transfer several images"):
            connector._handle_get_and_move_responses(responses, "C-GET")

    def test_failure_with_single_image_uid_string_raises(self):
        connector = self._connector()
        identifier = Dataset()
        identifier.FailedSOPInstanceUIDList = "1.2.3"
        responses = iter([(_status(0xA700), identifier)])
        with pytest.raises(RetriableDicomError, match="Failed to transfer several images"):
            connector._handle_get_and_move_responses(responses, "C-MOVE")

    def test_failure_without_identifier_raises(self):
        connector = self._connector()
        responses = iter([(_status(0xA700), None)])
        with pytest.raises(RetriableDicomError, match="Unexpected error during C-GET"):
            connector._handle_get_and_move_responses(responses, "C-GET")

    def test_missing_status_raises(self):
        connector = self._connector()
        # A missing status (None) models a timed-out C-MOVE; cast because the
        # method is typed for real status Datasets but must handle this edge.
        responses = cast(Iterator[tuple[Dataset, Dataset | None]], iter([(None, None)]))
        with pytest.raises(RetriableDicomError, match="Connection timed out"):
            connector._handle_get_and_move_responses(responses, "C-MOVE")


@pytest.mark.django_db
class TestSendCFind:
    """Cover C-FIND query model selection, limits and error branches."""

    def test_missing_query_retrieve_level_raises(self, mocker):
        connector = DimseConnector(DicomServerFactory.create(), auto_connect=False)
        # No QueryRetrieveLevel set on the query
        with pytest.raises(DicomError, match="Missing QueryRetrieveLevel"):
            list(connector.send_c_find(QueryDataset.create(PatientID="1")))

    def test_no_valid_query_model_raises(self, mocker):
        server = DicomServerFactory.create()
        server.study_root_find_support = False
        server.patient_root_find_support = False
        connector = DimseConnector(server, auto_connect=False)
        query = QueryDataset.create(QueryRetrieveLevel="STUDY", PatientID="1")
        with pytest.raises(DicomError, match="No valid Query/Retrieve Information Model"):
            list(connector.send_c_find(query))

    def test_limit_results_aborts_after_limit(self, mocker):
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=True)

        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        association_mock = create_association_mock()
        association_mock.is_alive.return_value = True
        associate_mock.return_value = association_mock
        association_mock.send_c_find.return_value = (
            DicomTestHelper.create_successful_c_find_responses(
                [
                    {"PatientID": "1", "QueryRetrieveLevel": "STUDY"},
                    {"PatientID": "2", "QueryRetrieveLevel": "STUDY"},
                    {"PatientID": "3", "QueryRetrieveLevel": "STUDY"},
                ]
            )
        )

        query = QueryDataset.create(QueryRetrieveLevel="STUDY", PatientID="1")
        results = list(connector.send_c_find(query, limit_results=2))

        # Only 2 results yielded, then abort_connection is called
        assert len(results) == 2
        assert association_mock.abort.called


@pytest.mark.django_db
class TestSendCGetMoveModelSelection:
    def test_c_get_no_valid_model_raises(self):
        server = DicomMoveServerFactory.create()  # get support disabled
        connector = DimseConnector(server, auto_connect=False)
        # No study uid -> can't pick a model
        query = QueryDataset.create(PatientID="1")
        with pytest.raises(DicomError, match="No valid Query/Retrieve Information Model for C-GET"):
            connector.send_c_get(query, MagicMock(), [])

    def test_c_move_no_valid_model_raises(self):
        server = DicomServerFactory.create()
        server.study_root_move_support = False
        server.patient_root_move_support = False
        connector = DimseConnector(server, auto_connect=False)
        query = QueryDataset.create(PatientID="1", StudyInstanceUID="1.123")
        with pytest.raises(
            DicomError, match="No valid Query/Retrieve Information Model for C-MOVE"
        ):
            connector.send_c_move(query, "DEST_AE")


@pytest.mark.django_db
class TestSendCStore:
    """Cover C-STORE success, warnings and the non-retriable error branches."""

    def _connector_with_assoc(self, mocker, status_code: int = Status.SUCCESS):
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=True)
        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        association_mock = create_association_mock()
        association_mock.is_alive.return_value = True
        association_mock.send_c_store.return_value = _status(status_code)
        associate_mock.return_value = association_mock
        return connector, association_mock

    def test_store_list_of_datasets_success(self, mocker):
        connector, association_mock = self._connector_with_assoc(mocker)
        ds = Dataset()
        ds.SOPInstanceUID = "1.2.3"
        ds.StudyInstanceUID = "1.123"

        connector.send_c_store([ds])

        association_mock.send_c_store.assert_called_once()

    def test_store_applies_modifier(self, mocker):
        connector, association_mock = self._connector_with_assoc(mocker)
        ds = Dataset()
        ds.SOPInstanceUID = "1.2.3"
        ds.StudyInstanceUID = "1.123"

        def modifier(dataset: Dataset) -> None:
            dataset.PatientID = "MODIFIED"

        connector.send_c_store([ds], modifier=modifier)

        stored = association_mock.send_c_store.call_args.args[0]
        assert stored.PatientID == "MODIFIED"

    def test_store_warning_status_recorded(self, mocker):
        # 0xB000 maps to STATUS_WARNING; should not raise
        connector, association_mock = self._connector_with_assoc(mocker, status_code=0xB007)
        ds = Dataset()
        ds.SOPInstanceUID = "1.2.3"
        ds.StudyInstanceUID = "1.123"

        connector.send_c_store([ds])

        association_mock.send_c_store.assert_called_once()

    def test_store_unsupported_server_raises(self, mocker):
        server = DicomServerFactory.create()
        server.store_scp_support = False
        connector = DimseConnector(server, auto_connect=False)
        with pytest.raises(DicomError, match="C-STORE operation not supported"):
            connector.send_c_store([Dataset()])

    def test_store_folder_not_a_directory_raises(self, mocker):
        connector, _ = self._connector_with_assoc(mocker)
        with tempfile.NamedTemporaryFile() as tmp:
            with pytest.raises(DicomError, match="not a valid folder"):
                connector.send_c_store(Path(tmp.name))

    def test_store_empty_folder_succeeds(self, mocker):
        connector, association_mock = self._connector_with_assoc(mocker)
        with tempfile.TemporaryDirectory() as tmp_dir:
            # An empty folder: nothing to store, no error
            connector.send_c_store(Path(tmp_dir))
        association_mock.send_c_store.assert_not_called()


class StorageScp:
    """A real storage SCP that records what it receives."""

    def __init__(self, transfer_syntaxes: list[UID]) -> None:
        self.received: list[Dataset] = []
        self.associations = 0
        self.on_association: Callable[[], None] = lambda: None

        ae = AE("STORESCP")
        for sop_class_uid in [CTImageStorage, MRImageStorage, SecondaryCaptureImageStorage]:
            # It accepts the first of its transfer syntaxes that a context offers
            ae.add_supported_context(sop_class_uid, transfer_syntaxes)
        server = ae.start_server(
            ("127.0.0.1", 0),
            block=False,
            evt_handlers=[
                # Unlike EVT_ACCEPTED, this is triggered before the other side gets the answer
                (evt.EVT_REQUESTED, self._handle_requested),
                (evt.EVT_C_STORE, self._handle_store),
            ],
        )
        assert server and server.socket
        self.server = server
        self.port = server.socket.getsockname()[1]

    def _handle_requested(self, event: evt.Event) -> None:
        self.associations += 1
        self.on_association()

    def _handle_store(self, event: evt.Event) -> int:
        ds = event.dataset
        ds.file_meta = event.file_meta
        self.received.append(ds)
        return 0x0000

    def create_connector(self) -> DimseConnector:
        server = DicomServerFactory.create(name="Archive", host="127.0.0.1", port=self.port)
        return DimseConnector(server)


@pytest.fixture
def start_storage_scp() -> Iterator[Callable[[list[UID]], StorageScp]]:
    scps: list[StorageScp] = []

    def start(transfer_syntaxes: list[UID]) -> StorageScp:
        scps.append(StorageScp(transfer_syntaxes))
        return scps[-1]

    yield start
    for scp in scps:
        scp.server.shutdown()


def _create_image(
    transfer_syntax: UID, sop_class_uid: UID = CTImageStorage, number: int = 1
) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = transfer_syntax
    ds.SOPClassUID = sop_class_uid
    ds.SOPInstanceUID = f"1.2.3.{number}"
    ds.StudyInstanceUID = "1.2.3"
    pixels = bytes([number, 2, 3, 4])
    ds.BitsAllocated = 8
    ds.PixelData = encapsulate([pixels]) if transfer_syntax.is_compressed else pixels
    ds["PixelData"].VR = "OB"
    return ds


def _get_formats(datasets: list[Dataset]) -> list[tuple[UID, UID, bytes]]:
    return sorted((ds.SOPClassUID, ds.file_meta.TransferSyntaxUID, ds.PixelData) for ds in datasets)


@pytest.mark.django_db
class TestSendCompressedImages:
    @pytest.mark.parametrize("transfer_syntax", [RLELossless, JPEG2000Lossless, JPEGLosslessSV1])
    def test_compressed_image_is_sent_unchanged(self, start_storage_scp, transfer_syntax: UID):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)
        ds = _create_image(transfer_syntax)

        scp.create_connector().send_c_store([ds])

        assert _get_formats(scp.received) == _get_formats([ds])
        assert scp.associations == 1

    def test_folder_with_different_formats(self, start_storage_scp, tmp_path: Path):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)
        datasets = [
            _create_image(ImplicitVRLittleEndian, number=1),
            _create_image(RLELossless, number=2),
            _create_image(RLELossless, number=3),
            _create_image(JPEG2000Lossless, number=4),
            _create_image(RLELossless, MRImageStorage, number=5),
        ]
        for index, ds in enumerate(datasets):
            ds.save_as(tmp_path / f"{index}.dcm", enforce_file_format=True)

        scp.create_connector().send_c_store(tmp_path)

        assert _get_formats(scp.received) == _get_formats(datasets)
        # One for the uncompressed images and at most one for each further format
        assert scp.associations <= 4

    def test_more_formats_than_fit_into_one_association(self, start_storage_scp):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)
        datasets = [
            _create_image(transfer_syntax, sop_class_uid)
            for sop_class_uid in [CTImageStorage, MRImageStorage, SecondaryCaptureImageStorage]
            for transfer_syntax in [
                RLELossless,
                JPEG2000Lossless,
                JPEGLosslessSV1,
                JPEGBaseline8Bit,
            ]
        ]

        scp.create_connector().send_c_store(datasets)

        assert _get_formats(scp.received) == _get_formats(datasets)

    @pytest.mark.parametrize(
        "transfer_syntax",
        [ImplicitVRLittleEndian, ExplicitVRLittleEndian, DeflatedExplicitVRLittleEndian],
    )
    def test_uncompressed_image_to_server_that_prefers_compressed_ones(
        self, start_storage_scp, transfer_syntax: UID
    ):
        scp = start_storage_scp([JPEG2000Lossless, ExplicitVRLittleEndian])
        ds = _create_image(transfer_syntax)

        scp.create_connector().send_c_store([ds])

        assert [ds.PixelData for ds in scp.received] == [ds.PixelData]
        assert scp.associations == 1

    def test_server_that_does_not_accept_the_format(self, start_storage_scp):
        scp = start_storage_scp([ImplicitVRLittleEndian, JPEG2000Lossless])

        with pytest.raises(
            FormatNotAcceptedError,
            match="Archive does not accept CT Image Storage with the transfer syntax RLE Lossless",
        ):
            scp.create_connector().send_c_store([_create_image(RLELossless)])

        assert not scp.received
        assert scp.associations == 1

    def test_folder_to_server_that_only_accepts_compressed_images(
        self, start_storage_scp, tmp_path: Path
    ):
        scp = start_storage_scp([JPEGBaseline8Bit])
        ds = _create_image(JPEGBaseline8Bit)
        ds.save_as(tmp_path / "image.dcm", enforce_file_format=True)

        scp.create_connector().send_c_store(tmp_path)

        assert _get_formats(scp.received) == _get_formats([ds])

    @pytest.mark.parametrize("transfer_syntax", [RLELossless, ExplicitVRLittleEndian])
    def test_other_format_to_server_that_only_accepts_compressed_images(
        self, start_storage_scp, transfer_syntax: UID
    ):
        scp = start_storage_scp([JPEGBaseline8Bit])

        with pytest.raises(FormatNotAcceptedError, match=transfer_syntax.name) as exc_info:
            scp.create_connector().send_c_store([_create_image(transfer_syntax)])

        assert not isinstance(exc_info.value, SopClassNotAcceptedError)
        assert not scp.received
        assert scp.associations == 1

    @pytest.mark.parametrize(
        "transfer_syntax, sop_class_uid",
        [(UID(""), CTImageStorage), (ImplicitVRLittleEndian, UID("1.2.3.4"))],
    )
    def test_format_that_is_not_offered_to_server_that_only_accepts_compressed_images(
        self, start_storage_scp, transfer_syntax: UID, sop_class_uid: UID
    ):
        scp = start_storage_scp([JPEGBaseline8Bit])
        ds = _create_image(ImplicitVRLittleEndian, sop_class_uid)
        ds.file_meta.TransferSyntaxUID = transfer_syntax

        with pytest.raises(FormatNotAcceptedError, match="any of the offered image formats"):
            scp.create_connector().send_c_store([ds])

        assert scp.associations == 1

    @pytest.mark.parametrize("transfer_syntax", [RLELossless, ImplicitVRLittleEndian])
    def test_server_that_does_not_accept_the_sop_class(
        self, start_storage_scp, transfer_syntax: UID
    ):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)

        with pytest.raises(
            SopClassNotAcceptedError, match="Archive does not accept Ultrasound Image Storage.$"
        ):
            scp.create_connector().send_c_store(
                [_create_image(transfer_syntax, UltrasoundImageStorage)]
            )

        assert not scp.received

    def test_uncompressed_image_with_sop_class_that_is_not_offered(self, start_storage_scp):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)

        with pytest.raises(ValueError, match="No presentation context"):
            scp.create_connector().send_c_store(
                [_create_image(ImplicitVRLittleEndian, UID("1.2.3.4"))]
            )

        assert scp.associations == 1

    @pytest.mark.parametrize("transfer_syntax", ["", "1." * 40 + "1"])
    def test_invalid_transfer_syntax_does_not_break_later_sends(
        self, start_storage_scp, transfer_syntax: str
    ):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)
        connector = scp.create_connector()
        invalid, valid = _create_image(RLELossless), _create_image(RLELossless)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            invalid.file_meta.TransferSyntaxUID = UID(transfer_syntax)

        with pytest.raises(ValueError):
            connector.send_c_store([invalid])
        connector.send_c_store([valid])

        assert _get_formats(scp.received) == _get_formats([valid])

    @pytest.mark.parametrize("sop_class_uid", ["", [CTImageStorage, MRImageStorage]])
    def test_file_with_invalid_sop_class_does_not_break_later_sends(
        self, start_storage_scp, tmp_path: Path, sop_class_uid: str | list[UID]
    ):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)
        connector = scp.create_connector()
        invalid, valid = _create_image(RLELossless), _create_image(RLELossless)
        invalid.SOPClassUID = sop_class_uid
        invalid.save_as(tmp_path / "invalid.dcm")

        with pytest.raises((ValueError, TypeError)):
            connector.send_c_store(tmp_path)
        connector.send_c_store([valid])

        assert _get_formats(scp.received) == _get_formats([valid])

    def test_abort_while_offering_another_format(self, start_storage_scp, tmp_path: Path):
        scp = start_storage_scp(ALL_TRANSFER_SYNTAXES)
        connector = scp.create_connector()
        for index in range(2):
            ds = _create_image(RLELossless, number=index)
            ds.save_as(tmp_path / f"{index}.dcm", enforce_file_format=True)

        def abort_second_association() -> None:
            if scp.associations == 2:
                connector.abort()

        scp.on_association = abort_second_association

        with pytest.raises(OperationAbortedError):
            connector.send_c_store(tmp_path)

        assert not scp.received
        assert scp.associations == 2


@pytest.mark.django_db
class TestOpenCloseConnection:
    def test_open_connection_cleans_dead_assoc(self, mocker):
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=False)

        # Simulate a stale, dead association
        dead_assoc = MagicMock()
        dead_assoc.is_alive.return_value = False
        connector.assoc = dead_assoc

        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        new_assoc = create_association_mock()
        new_assoc.is_established = True
        associate_mock.return_value = new_assoc

        connector.open_connection("C-FIND")

        assert connector.assoc is new_assoc
        assert connector._current_service == "C-FIND"

    def test_associate_raises_when_not_established(self, mocker):
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=False)

        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        failed_assoc = create_association_mock()
        failed_assoc.is_established = False
        associate_mock.return_value = failed_assoc

        # _associate raises RetriableDicomError; stamina retries are configured at
        # import-time, so disable them for this connect attempt to keep the test fast.
        mocker.patch(
            "adit.core.utils.dimse_connector.DimseConnector._associate",
            side_effect=RetriableDicomError("Could not connect"),
        )

        with pytest.raises(RetriableDicomError, match="Could not connect"):
            connector.open_connection("C-FIND")

    def test_close_connection_releases_and_resets(self, mocker):
        server = DicomServerFactory.create()
        connector = DimseConnector(server, auto_connect=False)
        assoc = create_association_mock()
        connector.assoc = assoc
        connector._current_service = "C-FIND"

        connector.close_connection()

        assoc.release.assert_called_once()
        assert connector.assoc is None
        assert connector._current_service is None


@pytest.mark.django_db
def test_c_move_batch_keeps_message_ids_within_16_bit(mocker):
    connector = DimseConnector(DicomServerFactory.create(), auto_connect=True)
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    associate_mock.return_value = create_association_mock()
    send_c_move = mocker.patch.object(connector, "_send_c_move")
    query = QueryDataset.create(PatientID="1", StudyInstanceUID="1.123")

    connector.send_c_move_batch([query] * 0x10001, "DEST_AE")

    msg_ids = [call.args[2] for call in send_c_move.call_args_list]
    assert max(msg_ids) == 0xFFFF
    assert msg_ids[0xFFFF] == 1


@pytest.mark.django_db
def test_c_move_batch_fails_retriably_once_the_association_is_no_longer_established(mocker):
    connector = DimseConnector(DicomServerFactory.create(), auto_connect=True)
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    assoc = create_association_mock()
    associate_mock.return_value = assoc

    def send_c_move(*args, **kwargs):
        # Like pynetdicom: the peer released or aborted after a failing C-MOVE, and the thread
        # of the association is still alive for a moment
        if not assoc.is_established:
            raise RuntimeError("The association must be established")
        assoc.is_established = False
        return iter([(_status(0xA701), None)])

    assoc.send_c_move.side_effect = send_c_move
    assoc.is_alive.return_value = True
    queries = [
        QueryDataset.create(
            QueryRetrieveLevel="IMAGE",
            PatientID="1",
            StudyInstanceUID="1.123",
            SeriesInstanceUID="1.123.1",
            SOPInstanceUID=f"1.123.1.{index}",
        )
        for index in range(2)
    ]

    with pytest.raises(RetriableDicomError, match="Lost the association"):
        connector.send_c_move_batch(queries, "DEST_AE")


# C-MOVE guard, against a real move SCP that sends no Pending responses while it is silent


def _sample_dataset() -> Dataset:
    return read_dataset(next(Path(f"{settings.BASE_PATH}/samples/dicoms").rglob("*.dcm")))


def _start_move_scp(
    port: int, silence: float, store_port: int | None = None, images: int = 0
) -> ThreadedAssociationServer:
    """A move SCP silent for `silence` s before its final response, or before each image."""
    sample = _sample_dataset()
    ae = AE("MOVESCP")
    ae.add_supported_context(StudyRootQueryRetrieveInformationModelMove)
    ae.add_requested_context(sample.SOPClassUID, sample.file_meta.TransferSyntaxUID)

    def handle_move(event):
        yield "127.0.0.1", store_port or 1
        if not images:
            time.sleep(silence)
        yield images
        for _ in range(images):
            time.sleep(silence)
            yield 0xFF00, sample

    server = ae.start_server(
        ("127.0.0.1", port), block=False, evt_handlers=[(evt.EVT_C_MOVE, handle_move)]
    )
    assert server
    return server


def _start_store_scp(port: int) -> ThreadedAssociationServer:
    ae = AE("STORESCP")
    ae.add_supported_context(_sample_dataset().SOPClassUID, ALL_TRANSFER_SYNTAXES)
    server = ae.start_server(
        ("127.0.0.1", port), block=False, evt_handlers=[(evt.EVT_C_STORE, lambda event: 0x0000)]
    )
    assert server
    return server


def _move_connector(port: int, **kwargs) -> DimseConnector:
    server = DicomServerFactory.create(host="127.0.0.1", port=port, ae_title="MOVESCP")
    return DimseConnector(server, dimse_timeout=1, **kwargs)


def _study_query() -> QueryDataset:
    return QueryDataset.create(QueryRetrieveLevel="STUDY", PatientID="1", StudyInstanceUID="1.2.3")


def _run(call: Callable[[], object], timeout: float = 15) -> BaseException | None:
    """Run the call in a thread, so that a hanging C-MOVE fails the test instead of blocking it."""
    outcome: list[BaseException | None] = []

    def run():
        try:
            call()
            outcome.append(None)
        except BaseException as err:
            outcome.append(err)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    assert outcome, "The C-MOVE did not end."
    return outcome[0]


def _guard_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "c-move-guard"]


@pytest.mark.django_db
def test_c_move_survives_silence_while_activity_continues():
    scp = _start_move_scp(9940, silence=3)
    connector = _move_connector(9940, auto_close=False)
    try:
        error = _run(
            lambda: connector.send_c_move(_study_query(), "DEST", last_activity=time.monotonic)
        )

        assert error is None
        # The association is kept open here, its own DIMSE timeout is back
        assert connector.assoc and connector.assoc.dimse_timeout == 1
        assert _guard_threads() == []
    finally:
        connector.close_connection()
        scp.shutdown()


@pytest.mark.django_db
def test_c_move_without_response_or_activity_is_aborted_after_the_dimse_timeout(caplog):
    scp = _start_move_scp(9941, silence=6)
    connector = _move_connector(9941)
    started_at = time.monotonic()
    try:
        with stamina.set_testing(True):
            error = _run(
                lambda: connector.send_c_move(
                    _study_query(), "DEST", last_activity=lambda: started_at
                )
            )

        assert isinstance(error, AssociationLostError)
        assert time.monotonic() - started_at < 4
        assert any(
            record.levelname == "WARNING" and "aborting" in record.getMessage()
            for record in caplog.records
        )
        assert _guard_threads() == []
    finally:
        scp.shutdown()


@pytest.mark.django_db
def test_c_move_pending_responses_reset_the_guard():
    store_scp = _start_store_scp(9943)
    scp = _start_move_scp(9942, silence=0.6, store_port=9943, images=3)
    connector = _move_connector(9942)
    started_at = time.monotonic()
    try:
        error = _run(
            lambda: connector.send_c_move(_study_query(), "DEST", last_activity=lambda: started_at)
        )

        assert error is None
        assert time.monotonic() - started_at > 1.5
    finally:
        scp.shutdown()
        store_scp.shutdown()


@pytest.mark.django_db
def test_c_move_without_activity_source_keeps_the_dimse_timeout():
    scp = _start_move_scp(9944, silence=3)
    connector = _move_connector(9944)
    try:
        with stamina.set_testing(True):
            error = _run(lambda: connector.send_c_move(_study_query(), "DEST"))

        assert isinstance(error, AssociationLostError)
    finally:
        scp.shutdown()


@pytest.mark.django_db
def test_guard_wakes_the_move_when_its_activity_source_fails(caplog):
    scp = _start_move_scp(9945, silence=30)
    connector = _move_connector(9945)

    def broken_activity() -> float:
        raise RuntimeError("broken")

    started_at = time.monotonic()
    try:
        with stamina.set_testing(True):
            error = _run(
                lambda: connector.send_c_move(_study_query(), "DEST", last_activity=broken_activity)
            )

        assert isinstance(error, AssociationLostError)
        assert time.monotonic() - started_at < 5
        assert any(record.levelname == "ERROR" for record in caplog.records)
        assert _guard_threads() == []
    finally:
        scp.shutdown()


@pytest.mark.django_db
def test_guard_firing_as_the_move_ends_spares_the_next_move():
    # Arrange: the guard fires only once the final response was handled, as when it arrives
    # at the moment the guard gives up waiting for it
    scp = _start_move_scp(9948, silence=0.5)
    connector = _move_connector(9948, auto_close=False)
    handle_responses = connector._handle_get_and_move_responses
    responses_handled = threading.Event()

    def handle_responses_then_signal(*args, **kwargs):
        try:
            return handle_responses(*args, **kwargs)
        finally:
            responses_handled.set()

    def activity_failing_late() -> float:
        responses_handled.wait(timeout=5)
        raise RuntimeError("broken")

    try:
        with (
            patch.object(
                connector,
                "_handle_get_and_move_responses",
                side_effect=handle_responses_then_signal,
            ),
            stamina.set_testing(True),
        ):
            # Act
            first_error = _run(
                lambda: connector.send_c_move(
                    _study_query(), "DEST", last_activity=activity_failing_late
                )
            )
            second_error = _run(
                lambda: connector.send_c_move(_study_query(), "DEST", last_activity=time.monotonic)
            )

        # Assert
        assert first_error is None
        assert second_error is None
    finally:
        connector.close_connection()
        scp.shutdown()


@pytest.mark.django_db
def test_c_move_returns_the_images_the_pacs_reports_as_sent():
    store_scp = _start_store_scp(9947)
    scp = _start_move_scp(9946, silence=0, store_port=9947, images=2)
    connector = _move_connector(9946)
    try:
        with stamina.set_testing(True):
            assert connector.send_c_move(_study_query(), "STORESCP") == 2
    finally:
        scp.shutdown()
        store_scp.shutdown()


@pytest.mark.django_db
class TestCMoveReportedCount:
    def _connector(self, mocker, *responses: list[tuple[Dataset, Dataset | None]]):
        associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
        association_mock = create_association_mock()
        association_mock.is_alive.return_value = True
        association_mock.send_c_move.side_effect = [iter(r) for r in responses]
        associate_mock.return_value = association_mock
        return DimseConnector(DicomServerFactory.create())

    def test_final_response_counts_completed_and_warning(self, mocker):
        connector = self._connector(
            mocker,
            [
                (
                    _status(
                        0xFF00, NumberOfRemainingSuboperations=2, NumberOfCompletedSuboperations=1
                    ),
                    None,
                ),
                (
                    _status(
                        0xB000,
                        NumberOfCompletedSuboperations=2,
                        NumberOfWarningSuboperations=1,
                        NumberOfFailedSuboperations=1,
                    ),
                    None,
                ),
            ],
        )
        with stamina.set_testing(True):
            assert connector.send_c_move(_study_query(), "DEST") == 3

    def test_without_final_counters_the_last_pending_response_counts(self, mocker):
        connector = self._connector(
            mocker,
            [
                (
                    _status(
                        0xFF00, NumberOfRemainingSuboperations=3, NumberOfCompletedSuboperations=0
                    ),
                    None,
                ),
                (
                    _status(
                        0xFF00,
                        NumberOfRemainingSuboperations=2,
                        NumberOfCompletedSuboperations=1,
                        NumberOfWarningSuboperations=0,
                    ),
                    None,
                ),
                (_status(0x0000), None),
            ],
        )
        with stamina.set_testing(True):
            assert connector.send_c_move(_study_query(), "DEST") == 3

    def test_without_any_counters_nothing_is_reported(self, mocker):
        connector = self._connector(mocker, [(_status(0x0000), None)])
        with stamina.set_testing(True):
            assert connector.send_c_move(_study_query(), "DEST") is None

    def test_a_success_without_any_sub_operation_reports_nothing(self, mocker):
        # The empty success of a busy PACS doesn't tell how many images there are
        connector = self._connector(
            mocker,
            [
                (
                    _status(
                        0x0000,
                        NumberOfCompletedSuboperations=0,
                        NumberOfFailedSuboperations=0,
                        NumberOfWarningSuboperations=0,
                    ),
                    None,
                )
            ],
        )
        with stamina.set_testing(True):
            assert connector.send_c_move(_study_query(), "DEST") is None

    def test_batch_reports_each_move_in_order(self, mocker):
        connector = self._connector(
            mocker,
            [(_status(0x0000, NumberOfCompletedSuboperations=1), None)],
            [(_status(0xA702), None)],  # A failure status, skipped
            [(_status(0x0000), None)],
        )
        assert connector.send_c_move_batch([_study_query()] * 3, "DEST") == [1, None, None]


# Aborting an operation from another thread


@pytest.mark.django_db
@pytest.mark.parametrize("last_activity", [time.monotonic, None])
def test_abort_ends_a_silent_c_move_without_retrying_it(
    mocker, last_activity: Callable[[], float] | None
):
    scp = _start_move_scp(9950, silence=3)
    connector = _move_connector(9950)
    # The abort must end the C-MOVE, not the timeout
    connector.dimse_timeout = 60
    associate = mocker.spy(AE, "associate")
    abort = threading.Timer(0.5, connector.abort)
    started_at = time.monotonic()
    abort.start()
    try:
        with stamina.set_testing(True, attempts=5):
            error = _run(
                lambda: connector.send_c_move(_study_query(), "DEST", last_activity=last_activity)
            )

        assert isinstance(error, OperationAbortedError)
        assert time.monotonic() - started_at < 2.5
        assert associate.call_count == 1
        assert _guard_threads() == []
    finally:
        abort.join()
        scp.shutdown()


@pytest.mark.django_db
def test_aborted_connector_opens_no_connection(mocker):
    associate = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    connector = DimseConnector(DicomServerFactory.create())

    connector.abort()

    with pytest.raises(OperationAbortedError):
        list(connector.send_c_find(_study_query()))
    with pytest.raises(OperationAbortedError):
        connector.send_c_move(_study_query(), "DEST")
    associate.assert_not_called()


@pytest.mark.django_db
def test_abort_while_connecting_sends_no_request(mocker):
    connector = DimseConnector(DicomServerFactory.create())
    association = create_association_mock()

    def associate(*args, **kwargs):
        connector.abort()
        return association

    mocker.patch("adit.core.utils.dimse_connector.AE.associate", side_effect=associate)

    with pytest.raises(OperationAbortedError):
        connector.send_c_move(_study_query(), "DEST")

    association.send_c_move.assert_not_called()
    association.abort.assert_called_once()
    assert connector.assoc is None


@pytest.mark.django_db
def test_abort_during_a_c_find_does_not_send_it_again(mocker):
    connector = DimseConnector(DicomServerFactory.create())
    association = create_association_mock()
    mocker.patch("adit.core.utils.dimse_connector.AE.associate", return_value=association)

    def send_c_find(*args, **kwargs):
        connector.abort()
        # What pynetdicom returns once the association is aborted
        yield Dataset(), None

    association.send_c_find.side_effect = send_c_find

    with stamina.set_testing(True, attempts=5):
        with pytest.raises(OperationAbortedError):
            list(connector.send_c_find(_study_query()))

    assert association.send_c_find.call_count == 1
