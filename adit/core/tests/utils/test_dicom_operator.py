import asyncio
import contextlib
import errno
import json
import logging
import socket
import struct
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import sleep

import pytest
import stamina
from django.conf import settings
from pydicom import Dataset
from pydicom.dataelem import RawDataElement
from pydicom.dataset import FileMetaDataset
from pydicom.tag import Tag
from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelFind,  # type: ignore
    StudyRootQueryRetrieveInformationModelFind,  # type: ignore
)
from pytest_django.fixtures import Settings
from pytest_mock import MockerFixture

from adit.core.errors import (
    DicomError,
    IncompleteFetchError,
    OperationAbortedError,
    RetriableDicomError,
)
from adit.core.factories import DicomWebServerFactory
from adit.core.utils.dicom_dataset import QueryDataset, ResultDataset
from adit.core.utils.dicom_operator import DicomOperator
from adit.core.utils.dicom_utils import read_dataset
from adit.core.utils.file_transmit import (
    REPLAY_SYNC_TOKEN,
    SUBSCRIBED_ACK,
    FileTransmitServer,
    FileTransmitSession,
)
from adit.core.utils.testing_helpers import (
    DicomTestHelper,
    create_association_mock,
    create_dicom_operator,
)

# SOPInstanceUIDs of images the re-fetch tests expect besides the sample image
IMAGE_B = "1.2.3.4.5.901"
IMAGE_C = "1.2.3.4.5.902"


def _make_result(**kwargs) -> ResultDataset:
    ds = Dataset()
    for key, value in kwargs.items():
        setattr(ds, key, value)
    return ResultDataset(ds)


def create_dicomweb_operator() -> DicomOperator:
    """A DicomOperator whose server only supports DICOMweb (QIDO/WADO/STOW)."""
    server = DicomWebServerFactory.create()
    return DicomOperator(server)


@pytest.mark.django_db
def test_find_patients(mocker: MockerFixture):
    # Arrange
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    responses = [{"PatientName": "Foo^Bar", "PatientID": "1001"}]
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        responses
    )
    dicom_operator = create_dicom_operator()

    # Act
    patients = list(dicom_operator.find_patients(QueryDataset.create(PatientName="Foo^Bar")))

    # Assert
    association_mock.send_c_find.assert_called_once()
    assert isinstance(association_mock.send_c_find.call_args.args[0], Dataset)
    assert patients[0].PatientID == responses[0]["PatientID"]
    assert (
        association_mock.send_c_find.call_args.args[1]
        == PatientRootQueryRetrieveInformationModelFind
    )


@pytest.mark.django_db
def test_find_studies_with_patient_root(mocker: MockerFixture):
    # Arrange
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    responses = [{"PatientID": "12345"}]
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        responses
    )
    dicom_operator = create_dicom_operator()

    # Act
    patients = list(dicom_operator.find_studies(QueryDataset.create(PatientID="12345")))

    # Assert
    association_mock.send_c_find.assert_called_once()
    assert isinstance(association_mock.send_c_find.call_args.args[0], Dataset)
    assert patients[0].PatientID == responses[0]["PatientID"]
    assert (
        association_mock.send_c_find.call_args.args[1] == StudyRootQueryRetrieveInformationModelFind
    )


@pytest.mark.django_db
def test_find_studies_with_study_root(mocker: MockerFixture):
    # Arrange
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    responses = [{"PatientName": "Foo^Bar"}]
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        responses
    )
    dicom_operator = create_dicom_operator()

    # Act
    patients = list(dicom_operator.find_studies(QueryDataset.create(PatientName="Foo^Bar")))

    # Assert
    association_mock.send_c_find.assert_called_once()
    assert isinstance(association_mock.send_c_find.call_args.args[0], Dataset)
    assert patients[0].PatientName == responses[0]["PatientName"]
    assert (
        association_mock.send_c_find.call_args.args[1] == StudyRootQueryRetrieveInformationModelFind
    )


@pytest.mark.django_db
def test_find_series(mocker: MockerFixture):
    # Arrange
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    responses = [{"PatientID": "12345", "StudyInstanceUID": "1.123"}]
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        responses
    )
    dicom_operator = create_dicom_operator()

    # Act
    patients = list(
        dicom_operator.find_series(QueryDataset.create(PatientID="12345", StudyInstanceUID="1.123"))
    )

    # Assert
    association_mock.send_c_find.assert_called_once()
    assert isinstance(association_mock.send_c_find.call_args.args[0], Dataset)
    assert patients[0].PatientID == responses[0]["PatientID"]
    assert (
        association_mock.send_c_find.call_args.args[1] == StudyRootQueryRetrieveInformationModelFind
    )


@pytest.mark.django_db
def test_download_series_with_c_get(mocker: MockerFixture):
    # Arrange
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    association_mock.send_c_get.return_value = DicomTestHelper.create_successful_c_get_response()
    path = Path(settings.BASE_PATH) / "samples" / "dicoms"
    ds = read_dataset(next(path.rglob("*.dcm")))
    received_ds = []
    dicom_operator = create_dicom_operator()

    # Act
    dicom_operator.fetch_series(
        ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: received_ds.append(ds)
    )

    # Assert
    association_mock.send_c_get.assert_called_once()

    # TODO: This test could be improved, unfortunately the callback of  fetch_series will never get
    # called when we just mock send_c_get. And so we can't assert anything on received_ds.


@pytest.mark.django_db
def test_download_series_with_c_move(settings: Settings, mocker: MockerFixture):
    # Arrange
    settings.FILE_TRANSMIT_HOST = "127.0.0.1"
    settings.FILE_TRANSMIT_PORT = 17999
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    association_mock.send_c_move.return_value = DicomTestHelper.create_successful_c_move_response()
    dicom_operator = create_dicom_operator()
    dicom_operator.server.study_root_get_support = False
    dicom_operator.server.patient_root_get_support = False
    path = Path(settings.BASE_PATH) / "samples" / "dicoms"
    file_path = next(path.rglob("*.dcm"))
    ds = read_dataset(file_path)
    responses = [{"SOPInstanceUID": ds.SOPInstanceUID}]
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        responses
    )

    subscribed_topic = ""
    subscribed_scope: str | None = None
    loops: list[asyncio.AbstractEventLoop] = []
    transmit_server = FileTransmitServer("127.0.0.1", 17999, write_timeout=30)

    def start_transmit_server():
        def on_subscribe(session: FileTransmitSession):
            nonlocal subscribed_topic, subscribed_scope
            subscribed_topic = session.topic
            subscribed_scope = session.scope
            loops.append(asyncio.get_running_loop())
            session.queue_synced(REPLAY_SYNC_TOKEN)  # Nothing replayed

        async def on_sync(session: FileTransmitSession, token: str):
            session.queue_synced(token)

        transmit_server.set_subscribe_handler(on_subscribe)
        transmit_server.set_sync_request_handler(on_sync)
        asyncio.run(transmit_server.start(), debug=True)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            subscribed_topic, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loops[0]).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    threading.Thread(target=start_transmit_server, daemon=True).start()

    # Make sure transmit server is started
    sleep(0.5)

    received_ds = []

    # Act
    dicom_operator.fetch_series(
        ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: received_ds.append(ds)
    )

    # Assert
    assert subscribed_topic == ds.StudyInstanceUID
    # So that the receiver replays only the images of the series
    assert subscribed_scope == ds.SeriesInstanceUID
    association_mock.send_c_move.assert_called_once()
    assert received_ds[0] == ds


def _frame_header(path: Path, metadata: dict[str, str]) -> bytes:
    """The frame header publish_file builds, for queueing a file to one session directly."""
    return struct.pack("!I", path.stat().st_size) + (json.dumps(metadata) + "\n").encode()


def _start_transmit_server(
    port: int,
    answer_sync: bool = True,
    before_sync: list[threading.Thread] | None = None,
    on_sync: Callable[[FileTransmitSession, str], Awaitable[bool]] | None = None,
    replayed: list[tuple[Path, dict[str, str]]] | None = None,
    replay_interval: float = 0,
    confirm_replay: bool = True,
) -> tuple[FileTransmitServer, asyncio.AbstractEventLoop]:
    """Run a file transmit server in its own thread like the receiver container does.

    Like the receiver, it replays the files it holds for the study (`replayed`, each with its
    metadata, `replay_interval` s apart) right after each subscription and confirms that.

    Like the receiver, it answers a sync request only after the publishes the test scheduled
    before it (`before_sync`, e.g. the receiver's backlog). `on_sync` runs on the server's loop
    before the answer (publish there with `await server.publish_file(...)`) and returns
    whether to answer.
    """
    server = FileTransmitServer("127.0.0.1", port, write_timeout=30)

    async def sync_handler(session: FileTransmitSession, token: str):
        for publish in list(before_sync or []):
            if publish.ident is not None:
                await asyncio.to_thread(publish.join)
        if on_sync and not await on_sync(session, token):
            return
        if answer_sync:
            session.queue_synced(token)

    server.set_sync_request_handler(sync_handler)

    async def replay(session: FileTransmitSession) -> None:
        for file_path, metadata in replayed or []:
            await asyncio.sleep(replay_interval)
            session.queue_frame(_frame_header(file_path, metadata), file_path)
        if confirm_replay:
            session.queue_synced(REPLAY_SYNC_TOKEN)

    server.set_subscribe_handler(replay)
    loops: list[asyncio.AbstractEventLoop] = []
    started = threading.Event()

    async def serve():
        loops.append(asyncio.get_running_loop())
        started.set()
        await server.start()

    threading.Thread(target=asyncio.run, args=(serve(),), daemon=True).start()
    started.wait()
    sleep(0.5)  # Make sure transmit server is listening
    return server, loops[0]


def _setup_c_move_operator(settings: Settings, mocker: MockerFixture, port: int):
    settings.FILE_TRANSMIT_HOST = "127.0.0.1"
    settings.FILE_TRANSMIT_PORT = port
    settings.C_MOVE_DOWNLOAD_TIMEOUT = 1
    settings.C_MOVE_SYNC_TIMEOUT = 10
    settings.C_MOVE_REFETCH_ATTEMPTS = 2
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = 50
    settings.C_MOVE_FAIL_ON_INCOMPLETE = True
    associate_mock = mocker.patch("adit.core.utils.dimse_connector.AE.associate")
    association_mock = create_association_mock()
    associate_mock.return_value = association_mock
    association_mock.send_c_move.return_value = DicomTestHelper.create_successful_c_move_response()
    dicom_operator = create_dicom_operator()
    dicom_operator.server.study_root_get_support = False
    dicom_operator.server.patient_root_get_support = False
    path = Path(settings.BASE_PATH) / "samples" / "dicoms"
    file_path = next(path.rglob("*.dcm"))
    ds = read_dataset(file_path)
    return dicom_operator, association_mock, file_path, ds


@pytest.mark.django_db
def test_c_move_images_sent_right_away_reach_the_worker(settings: Settings, mocker: MockerFixture):
    # Arrange
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17998
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17998)

    def send_c_move(*args, **kwargs):
        # The PACS starts sending images as soon as it got the C-MOVE request
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received_ds = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received_ds.append
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert received_ds == [ds]


@pytest.mark.django_db
def test_c_move_replay_confirmation_is_no_delivery_confirmation(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: the receiver confirms its replay right after the subscription, the C-MOVE's
    # images only come later
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17952
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17952)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[Dataset] = []

    # Act
    try:
        with caplog.at_level(logging.INFO):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
            )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: the image of the C-MOVE didn't arrive late
    assert received == [ds]
    assert not _late_image_entries(caplog)


@pytest.mark.django_db
def test_c_move_is_not_sent_when_receiver_is_unreachable(settings: Settings, mocker: MockerFixture):
    # Arrange: nothing listens on the file transmit port
    dicom_operator, association_mock, _, ds = _setup_c_move_operator(settings, mocker, 17997)
    settings.C_MOVE_SUBSCRIBE_TIMEOUT = 2
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )

    # Act / Assert
    with pytest.raises(RetriableDicomError, match="receiver"):
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    association_mock.send_c_move.assert_not_called()


@pytest.mark.django_db
def test_c_move_fails_when_receiver_connection_drops(settings: Settings, mocker: MockerFixture):
    # Arrange: two images expected, the receiver sends one and then drops the connection
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17996
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": "1.2.3.4.5.999"}]
    )
    data = file_path.read_bytes()
    metadata = (json.dumps({"SOPInstanceUID": ds.SOPInstanceUID}) + "\n").encode()
    listener = socket.create_server(("127.0.0.1", 17996))

    def serve_one_file_then_drop():
        conn, _ = listener.accept()
        with conn:
            conn.recv(1024)  # topic
            conn.sendall(SUBSCRIBED_ACK + struct.pack("!I", len(data)) + metadata + data)

    threading.Thread(target=serve_one_file_then_drop, daemon=True).start()
    received_ds = []

    # Act / Assert
    try:
        with pytest.raises(RetriableDicomError, match="receiver"):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received_ds.append
            )
    finally:
        listener.close()
    assert received_ds == [ds]
    # Nobody would take the images of a C-MOVE
    association_mock.send_c_move.assert_not_called()


@pytest.mark.django_db
def test_c_move_raises_errors_of_the_consumer_itself(settings: Settings, mocker: MockerFixture):
    # Arrange: the consumer thread fails before it could subscribe
    dicom_operator, association_mock, _, ds = _setup_c_move_operator(settings, mocker, 17982)
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    mocker.patch(
        "adit.core.utils.dicom_operator.FileTransmitClient", side_effect=RuntimeError("bug")
    )

    # Act / Assert: the real cause, not a misleading "could not subscribe"
    with pytest.raises(RuntimeError, match="bug"):
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )


@pytest.mark.django_db
def test_c_move_images_arriving_after_a_long_move_are_received(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the move takes longer than the download timeout and the receiver only
    # delivers the image shortly after the move finished
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17995
    )
    settings.C_MOVE_DOWNLOAD_TIMEOUT = 2
    # Shorter than the move, so the wait for the confirmation must start when the move ended
    settings.C_MOVE_SYNC_TIMEOUT = 2
    settings.C_MOVE_REFETCH_ATTEMPTS = 0
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    pending_publishes: list[threading.Thread] = []
    transmit_server, loop = _start_transmit_server(17995, before_sync=pending_publishes)

    def publish():
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    # Still in the receiver's backlog when the move ends
    delayed_publish = threading.Timer(1.2, publish)
    pending_publishes.append(delayed_publish)

    def send_c_move(*args, **kwargs):
        sleep(settings.C_MOVE_DOWNLOAD_TIMEOUT + 0.5)
        delayed_publish.start()
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received_ds = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received_ds.append
        )
    finally:
        delayed_publish.cancel()
        if delayed_publish.ident is not None:
            delayed_publish.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert received_ds == [ds]


@pytest.mark.django_db
@pytest.mark.parametrize("answer_sync", [True, False])
def test_c_move_images_of_other_fetches_do_not_extend_the_wait(
    settings: Settings, mocker: MockerFixture, answer_sync: bool
):
    # Arrange: one of two expected images never arrives, while another fetch of the same
    # study keeps receiving images on the same topic
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17994
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": "1.2.3.4.5.999"}]
    )
    transmit_server, loop = _start_transmit_server(17994, answer_sync=answer_sync)
    stop_other_fetch = threading.Event()

    def publish(image_uid: str):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": image_uid}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def other_fetch():
        deadline = time.time() + 8
        while not stop_other_fetch.wait(0.2) and time.time() < deadline:
            # The fetch under test may end its subscription in the middle of a publish
            with contextlib.suppress(Exception):
                publish("9.9.9.9")

    other_fetch_thread = threading.Thread(target=other_fetch, daemon=True)

    def send_c_move(*args, **kwargs):
        publish(ds.SOPInstanceUID)
        other_fetch_thread.start()
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False
    settings.C_MOVE_REFETCH_ATTEMPTS = 0
    settings.C_MOVE_SYNC_TIMEOUT = 1

    # Act
    start = time.time()
    try:
        if answer_sync:
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
        else:
            with pytest.raises(RetriableDicomError, match="did not confirm"):
                dicom_operator.fetch_series(
                    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
                )
    finally:
        stop_other_fetch.set()
        if other_fetch_thread.ident is not None:
            other_fetch_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: neither the wait for the confirmation nor the one for late images is extended
    timeout = settings.C_MOVE_DOWNLOAD_TIMEOUT if answer_sync else settings.C_MOVE_SYNC_TIMEOUT
    assert time.time() - start < 2 * timeout + 2


@pytest.mark.django_db
def test_c_move_removes_an_image_still_handled_when_the_fetch_ends(
    settings: Settings, mocker: MockerFixture, tmp_path: Path
):
    # Arrange: handling the image takes longer than the wait for the confirmation. As the
    # event loop has only one thread, nothing else handed over to a thread could start.
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17900
    )
    settings.C_MOVE_SYNC_TIMEOUT = 1
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17900)
    mocker.patch.object(tempfile, "tempdir", str(tmp_path))

    def create_loop_with_one_thread() -> asyncio.AbstractEventLoop:
        consumer_loop = asyncio.new_event_loop()
        consumer_loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        return consumer_loop

    run = asyncio.run
    mocker.patch.object(
        asyncio,
        "run",
        side_effect=lambda main, **kwargs: run(
            main, loop_factory=create_loop_with_one_thread, **kwargs
        ),
    )

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    handled_files: list[list[Path]] = []

    def handle_image(ds: Dataset):
        handled_files.append(list(tmp_path.iterdir()))
        sleep(2.5)

    # Act
    try:
        with pytest.raises(RetriableDicomError, match="did not confirm"):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, handle_image
            )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert [len(files) for files in handled_files] == [1]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.django_db
def test_c_move_study_fetch_finishes_the_series_query_before_querying_images(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: a PACS mixes up the responses when a second C-FIND is sent on the
    # association while the first one still streams its results
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17987
    )
    streaming_queries: list[str] = []
    nested_queries: list[str] = []

    def send_c_find(query_ds: Dataset, *args, **kwargs):
        level = query_ds.QueryRetrieveLevel
        if streaming_queries:
            nested_queries.append(level)

        def responses():
            streaming_queries.append(level)
            try:
                if level == "SERIES":
                    data = [{"SeriesInstanceUID": ds.SeriesInstanceUID, "Modality": ds.Modality}]
                else:
                    data = [{"SOPInstanceUID": ds.SOPInstanceUID}]
                yield from DicomTestHelper.create_successful_c_find_responses(data)
            finally:
                streaming_queries.remove(level)

        return responses()

    association_mock.send_c_find.side_effect = send_c_find
    transmit_server, loop = _start_transmit_server(17987)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received_ds = []

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received_ds.append)
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert nested_queries == []
    assert received_ds == [ds]


def _failed_c_move_response():
    status = Dataset()
    status.Status = 0xA702  # Out of resources
    return iter([(status, None)])


def _setup_refetch(
    settings: Settings,
    mocker: MockerFixture,
    port: int,
    deliver: set[str],
    images: dict[str, str | None] | None = None,
    on_sync: Callable[[FileTransmitSession, str], Awaitable[bool]] | None = None,
    replayed: list[str | None] | None = None,
    series_counts: dict[str | None, int | None] | None = None,
    reported: int | None = None,
):
    """The sample image and `images` (by default B and C) are expected, each image maps to
    its series (None for the series of the sample image). The first C-MOVE only delivers
    the sample image, IMAGE-level
    C-MOVEs deliver the requested image if it is in `deliver`, otherwise they fail with a
    failure status ("fail" in `deliver`), lose the association ("lose", or "peer abort" while
    the association still counts as alive) or deliver nothing.
    With "late", image C arrives late while image B (not delivered) is fetched again. With
    "delayed", the requested images are still in the receiver's backlog for longer than the
    grace when their C-MOVE finished. With "after sync", the images in `deliver` arrive half a
    grace after the first sync was answered, as from a PACS that sends after its final C-MOVE
    response. With "slow sync", the first sync is answered only after 1.5 graces without any
    image. `on_sync` is passed to the transmit server, which replays the `replayed` images
    (None for the sample image). The SERIES-level C-FIND counts the images of each series as
    listed, unless `series_counts` sets the count of a series (None for the series of the sample
    image) or omits it (None as count). The first C-MOVE reports `reported` images as sent, if
    given."""
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(settings, mocker, port)
    # Most images are missing after the first C-MOVE
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = 100
    image_series = {ds.SOPInstanceUID: ds.SeriesInstanceUID} | {
        image_uid: series_uid or ds.SeriesInstanceUID
        for image_uid, series_uid in (images or {IMAGE_B: None, IMAGE_C: None}).items()
    }

    def send_c_find(query_ds: Dataset, *args, **kwargs):
        if query_ds.QueryRetrieveLevel == "SERIES":
            counts: dict[str, int | None] = dict(Counter(image_series.values()))
            for series_uid, count in (series_counts or {}).items():
                counts[series_uid or ds.SeriesInstanceUID] = count
            data = [
                {"SeriesInstanceUID": uid, "Modality": ds.Modality}
                | ({} if count is None else {"NumberOfSeriesRelatedInstances": count})
                for uid, count in counts.items()
                if query_ds.get("SeriesInstanceUID") in (None, "", uid)
            ]
        else:
            data = [
                {"SOPInstanceUID": image_uid}
                for image_uid, series_uid in image_series.items()
                if series_uid == query_ds.SeriesInstanceUID
            ]
        return DicomTestHelper.create_successful_c_find_responses(data)

    association_mock.send_c_find.side_effect = send_c_find
    refetch_missing_images = mocker.spy(dicom_operator, "_refetch_missing_images")
    requested: list[tuple[str, str, str]] = []
    delayed_publishes: list[threading.Thread] = []
    late_publishes: list[threading.Timer] = []
    syncs = 0

    async def answer_sync(session: FileTransmitSession, token: str) -> bool:
        nonlocal syncs
        syncs += 1
        if "slow sync" in deliver and syncs == 1:
            await asyncio.sleep(1.5 * settings.C_MOVE_DOWNLOAD_TIMEOUT)
        if "after sync" in deliver and syncs == 1:
            for image_uid in deliver & {IMAGE_B, IMAGE_C}:
                late_publish = threading.Timer(
                    0.5 * settings.C_MOVE_DOWNLOAD_TIMEOUT, publish, args=[image_uid]
                )
                late_publishes.append(late_publish)
                late_publish.start()
        return await on_sync(session, token) if on_sync else True

    transmit_server, loop = _start_transmit_server(
        port,
        before_sync=delayed_publishes,
        on_sync=answer_sync,
        replayed=[
            (file_path, {"SOPInstanceUID": uid or ds.SOPInstanceUID}) for uid in replayed or []
        ],
    )

    def publish(image_uid: str):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": image_uid}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def send_c_move(query_ds: Dataset, *args, **kwargs):
        if query_ds.QueryRetrieveLevel != "IMAGE":
            publish(ds.SOPInstanceUID)
            if reported is not None:
                return _c_move_response(reported)
            return DicomTestHelper.create_successful_c_move_response()

        image_uid = query_ds.SOPInstanceUID
        requested.append((query_ds.QueryRetrieveLevel, query_ds.SeriesInstanceUID, image_uid))
        if "late" in deliver and image_uid == IMAGE_B:
            publish(IMAGE_C)
            # Let the consumer hand it over
            missing_images = refetch_missing_images.call_args.args[0].missing_images
            deadline = time.monotonic() + 5
            while IMAGE_C in missing_images:
                assert time.monotonic() < deadline
                sleep(0.01)
        if image_uid in deliver and "delayed" in deliver:
            delay = 1.5 * settings.C_MOVE_DOWNLOAD_TIMEOUT
            delayed_publishes.append(threading.Timer(delay, publish, args=[image_uid]))
            delayed_publishes[-1].start()
        elif image_uid in deliver:
            publish(image_uid)
        elif "fail" in deliver:
            return _failed_c_move_response()
        elif "lose" in deliver:
            # How pynetdicom reports a timed out or aborted association
            association_mock.is_alive.return_value = False
            return iter([(Dataset(), None)])
        elif "peer abort" in deliver:
            # Its reactor thread only stops a moment after an A-ABORT of the peer
            return iter([(Dataset(), None)])
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move

    def stop():
        for late_publish in late_publishes:
            late_publish.cancel()
        for publish_thread in delayed_publishes + late_publishes:
            if publish_thread.ident is not None:
                publish_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    return dicom_operator, ds, requested, stop


@pytest.mark.django_db
def test_c_move_refetches_missing_images_on_one_association(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17993, deliver={IMAGE_B, IMAGE_C}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    open_connection = mocker.spy(dicom_operator.dimse_connector, "open_connection")
    received: list[str] = []

    # Act
    try:
        with caplog.at_level(logging.INFO):
            dicom_operator.fetch_series(
                ds.PatientID,
                ds.StudyInstanceUID,
                ds.SeriesInstanceUID,
                lambda ds: received.append(ds.SOPInstanceUID),
            )
    finally:
        stop()

    # Re-fetched images are expected, not late
    assert not _late_image_entries(caplog)

    # Assert
    assert len(received) == 3
    assert requested == [
        ("IMAGE", ds.SeriesInstanceUID, IMAGE_B),
        ("IMAGE", ds.SeriesInstanceUID, IMAGE_C),
    ]
    # C-FIND, first C-MOVE and one association for both IMAGE-level C-MOVEs
    assert open_connection.call_count == 3
    assert dicom_operator.dimse_connector.auto_close is True
    assert dicom_operator.dimse_connector.assoc is None


@pytest.mark.django_db
def test_c_move_skipped_when_the_receiver_replays_every_image(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the receiver still holds every image, e.g. from an attempt whose worker restarted
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17951, deliver=set(), replayed=[None, IMAGE_B, IMAGE_C]
    )
    received: list[str] = []
    send_c_move = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert
    assert len(received) == 3
    send_c_move.assert_not_called()


@pytest.mark.parametrize("series_count", [4, None], ids=["capped list", "no count"])
@pytest.mark.django_db
def test_c_move_not_skipped_when_the_series_count_doesnt_confirm_the_list(
    settings: Settings, mocker: MockerFixture, series_count: int | None
):
    # Arrange: the receiver replays every listed image, but the series holds more images than
    # the list (its IMAGE-level C-FIND is capped), or its count is unknown
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings,
        mocker,
        17940,
        deliver=set(),
        replayed=[None, IMAGE_B, IMAGE_C],
        series_counts={None: series_count},
    )
    send_c_move = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert: only the C-MOVE as a whole can show which images the list misses
    assert [call.args[0].QueryRetrieveLevel for call in send_c_move.call_args_list] == ["SERIES"]


@pytest.mark.django_db
def test_c_move_refetches_only_what_the_replay_missed(settings: Settings, mocker: MockerFixture):
    # Arrange: the receiver still holds two of the three images
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17950, deliver={IMAGE_C}, replayed=[None, IMAGE_B]
    )
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = 50
    send_c_move = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert: only the missing image is requested from the PACS
    assert len(received) == 3
    assert requested == [("IMAGE", ds.SeriesInstanceUID, IMAGE_C)]
    assert [call.args[0].QueryRetrieveLevel for call in send_c_move.call_args_list] == ["IMAGE"]


@pytest.mark.django_db
def test_c_move_full_move_when_the_replay_brought_little(settings: Settings, mocker: MockerFixture):
    # Arrange: the receiver still holds one of the three images, too few to request the
    # others one by one
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17949, deliver={IMAGE_C}, replayed=[IMAGE_B]
    )
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = 50
    send_c_move = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert: the C-MOVE of the series delivers the sample, image C comes one by one
    assert len(received) == 3
    levels = [call.args[0].QueryRetrieveLevel for call in send_c_move.call_args_list]
    assert levels == ["SERIES", "IMAGE"]
    assert requested == [("IMAGE", ds.SeriesInstanceUID, IMAGE_C)]


@pytest.mark.django_db
def test_c_move_waits_for_a_long_replay(settings: Settings, mocker: MockerFixture):
    # Arrange: replaying the images takes longer than the sync timeout, while each one
    # comes within it
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17948
    )
    settings.C_MOVE_SYNC_TIMEOUT = 1

    def send_c_find(query_ds: Dataset, *args, **kwargs):
        if query_ds.QueryRetrieveLevel == "SERIES":
            data = [
                {"SeriesInstanceUID": ds.SeriesInstanceUID, "NumberOfSeriesRelatedInstances": 3}
            ]
        else:
            data = [{"SOPInstanceUID": uid} for uid in [ds.SOPInstanceUID, IMAGE_B, IMAGE_C]]
        return DicomTestHelper.create_successful_c_find_responses(data)

    association_mock.send_c_find.side_effect = send_c_find
    transmit_server, loop = _start_transmit_server(
        17948,
        replayed=[
            (file_path, {"SOPInstanceUID": uid}) for uid in [ds.SOPInstanceUID, IMAGE_B, IMAGE_C]
        ],
        replay_interval=0.6,
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert len(received) == 3
    association_mock.send_c_move.assert_not_called()


@pytest.mark.django_db
def test_c_move_goes_on_without_a_replay_confirmation(settings: Settings, mocker: MockerFixture):
    # Arrange: the receiver doesn't confirm a replay, e.g. an older one during an update
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17947
    )
    settings.C_MOVE_SYNC_TIMEOUT = 1
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17947, confirm_replay=False)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: the replay only saves work, so the download doesn't depend on it
    assert received == [ds]


@pytest.mark.django_db
def test_c_move_with_a_capped_list_waits_for_the_images_the_receiver_still_forwards(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the IMAGE-level C-FIND lists only the sample image, and the PACS reports no
    # sub-operations. An unlisted image of the series is still in the receiver's backlog
    # when the C-MOVE ends.
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17939
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    series_metadata = {"SeriesInstanceUID": ds.SeriesInstanceUID}

    async def publish_backlog(session: FileTransmitSession, token: str) -> bool:
        await transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": IMAGE_B} | series_metadata
        )
        return True

    transmit_server, loop = _start_transmit_server(17939, on_sync=publish_backlog)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID} | series_metadata
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: the receiver's confirmation comes behind the unlisted image
    assert len(received) == 2


@pytest.mark.django_db
def test_c_move_is_sent_when_the_replay_shows_the_list_is_short(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the receiver replays the listed image and one of the series the list misses,
    # so the list is capped and more images may be missing
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17946
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    series_metadata = {"SeriesInstanceUID": ds.SeriesInstanceUID}
    transmit_server, loop = _start_transmit_server(
        17946,
        replayed=[
            (file_path, {"SOPInstanceUID": ds.SOPInstanceUID} | series_metadata),
            (file_path, {"SOPInstanceUID": IMAGE_B} | series_metadata),
        ],
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert len(received) == 2
    association_mock.send_c_move.assert_called_once()


@pytest.mark.django_db
def test_c_move_activity_counts_every_frame_of_its_images(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: a PACS sending a study again after a retry sends duplicates first, which
    # must keep the C-MOVE alive as well, while images of other fetches of the study must not
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17966
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": IMAGE_B}]
    )
    transmit_server, loop = _start_transmit_server(17966)
    send_c_move_spy = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")
    advanced: list[bool] = []

    def publish(image_uid: str):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": image_uid}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def publish_and_wait_for_activity(
        image_uid: str, last_activity: Callable[[], float], wait: float = 5
    ):
        before = last_activity()
        sleep(0.01)
        publish(image_uid)
        deadline = time.monotonic() + wait
        while last_activity() == before and time.monotonic() < deadline:
            sleep(0.01)
        advanced.append(last_activity() > before)

    def send_c_move(*args, **kwargs):
        last_activity = send_c_move_spy.call_args.args[3]
        publish_and_wait_for_activity(ds.SOPInstanceUID, last_activity)
        publish_and_wait_for_activity(ds.SOPInstanceUID, last_activity)  # A duplicate
        publish_and_wait_for_activity("9.9.9.9", last_activity, wait=1)  # Of another fetch
        publish_and_wait_for_activity(IMAGE_B, last_activity)
        # Nothing is missing anymore, while the PACS may still be sending
        publish_and_wait_for_activity(ds.SOPInstanceUID, last_activity)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert advanced == [True, True, False, True, True]


@pytest.mark.django_db
def test_c_move_hands_over_images_missing_from_the_list(settings: Settings, mocker: MockerFixture):
    # Arrange: the IMAGE-level C-FIND of a PACS that caps its results lists only one of the
    # series' images, while the C-MOVE sends all of them
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17963
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17963)

    def publish(image_uid: str):
        metadata = {"SOPInstanceUID": image_uid, "SeriesInstanceUID": ds.SeriesInstanceUID}
        publish = transmit_server.publish_file(ds.StudyInstanceUID, file_path, metadata)
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def send_c_move(*args, **kwargs):
        publish(IMAGE_B)
        publish(IMAGE_B)  # A duplicate
        publish(ds.SOPInstanceUID)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: the image outside the list is part of the series, so it is handed over once
    assert received == [ds.SOPInstanceUID, ds.SOPInstanceUID]  # The file holds the sample
    assert dicom_operator.dimse_connector.assoc is None


@pytest.mark.django_db
def test_c_move_series_fetch_ignores_other_series(settings: Settings, mocker: MockerFixture):
    # Arrange: while a series is fetched, another fetch of the study receives another series
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17962
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17962)
    send_c_move_spy = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")
    other_series_advanced: list[bool] = []

    def publish(image_uid: str, series_uid: str):
        metadata = {"SOPInstanceUID": image_uid, "SeriesInstanceUID": series_uid}
        publish = transmit_server.publish_file(ds.StudyInstanceUID, file_path, metadata)
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def send_c_move(*args, **kwargs):
        last_activity = send_c_move_spy.call_args.args[3]
        before = last_activity()
        sleep(0.01)
        publish(IMAGE_B, "1.2.3.4.5.6.7.8.9")
        sleep(1)
        other_series_advanced.append(last_activity() > before)
        publish(ds.SOPInstanceUID, ds.SeriesInstanceUID)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert received == [ds]
    assert other_series_advanced == [False]


@pytest.mark.django_db
@pytest.mark.parametrize("calling_ae", ["PACS_SEND", "FORGER"])
def test_c_move_takes_images_only_from_accepted_calling_ae_titles(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture, calling_ae: str
):
    # Arrange: the server accepts images only from the AE title its PACS sends them with
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17944
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 0
    dicom_operator.server.accepted_calling_ae_titles = "PACS_SEND, PACS_QR"
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17944)
    send_c_move_spy = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")
    advanced: list[bool] = []

    def send_c_move(*args, **kwargs):
        last_activity = send_c_move_spy.call_args.args[3]
        before = last_activity()
        sleep(0.01)
        metadata = {"SOPInstanceUID": ds.SOPInstanceUID, "CallingAETitle": calling_ae}
        publish = transmit_server.publish_file(ds.StudyInstanceUID, file_path, metadata)
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        sleep(0.5)
        advanced.append(last_activity() > before)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[Dataset] = []

    # Act
    try:
        with caplog.at_level(logging.WARNING):
            if calling_ae == "PACS_SEND":
                dicom_operator.fetch_series(
                    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
                )
            else:
                with pytest.raises(RetriableDicomError, match="Failed to fetch all images"):
                    dicom_operator.fetch_series(
                        ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
                    )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: an image from another AE title is neither taken nor counted as activity
    accepted = calling_ae == "PACS_SEND"
    assert received == ([ds] if accepted else [])
    assert advanced == [accepted]
    skipped = [r.getMessage() for r in caplog.records if "not accepted" in r.getMessage()]
    assert len(skipped) == (0 if accepted else 1)


def _c_move_response(completed: int):
    """The final response of a C-MOVE that reports how many images it sent."""
    status = Dataset()
    status.Status = 0x0000
    status.NumberOfCompletedSuboperations = completed
    status.NumberOfFailedSuboperations = 0
    status.NumberOfWarningSuboperations = 0
    return iter([(status, None)])


def _capped_entries(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if "capped" in record.getMessage()]


def _setup_short_list(settings: Settings, mocker: MockerFixture, port: int, reported: int):
    """A series fetch whose IMAGE-level C-FIND lists only the sample image, while the C-MOVE
    reports `reported` images sent. The C-MOVE delivers the sample image, image B (unlisted)
    stays in the receiver's backlog until the sync. Returns the operator, the sample and a
    stop function."""
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(settings, mocker, port)
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    pending_publishes: list[threading.Thread] = []
    transmit_server, loop = _start_transmit_server(port, before_sync=pending_publishes)

    def publish(image_uid: str):
        metadata = {"SOPInstanceUID": image_uid, "SeriesInstanceUID": ds.SeriesInstanceUID}
        publish = transmit_server.publish_file(ds.StudyInstanceUID, file_path, metadata)
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def send_c_move(*args, **kwargs):
        publish(ds.SOPInstanceUID)
        backlog = threading.Timer(0.5, publish, args=[IMAGE_B])
        pending_publishes.append(backlog)
        backlog.start()
        return _c_move_response(reported)

    association_mock.send_c_move.side_effect = send_c_move

    def stop():
        for publish_thread in pending_publishes:
            publish_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    return dicom_operator, association_mock, ds, stop


@pytest.mark.django_db
def test_c_move_waits_for_images_beyond_a_short_list(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: the PACS reports both images sent, while its C-FIND listed only one
    dicom_operator, _, ds, stop = _setup_short_list(settings, mocker, 17961, reported=2)
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
        )
    finally:
        stop()

    # Assert: the unlisted image still in the receiver's backlog was waited for
    assert len(received) == 2
    assert len(_capped_entries(caplog)) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("fail_on_incomplete", [True, False])
def test_c_move_short_list_with_lost_images_is_incomplete(
    settings: Settings,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
    fail_on_incomplete: bool,
):
    # Arrange: the PACS reports three images sent, but only two of them arrive
    dicom_operator, association_mock, ds, stop = _setup_short_list(
        settings, mocker, 17960, reported=3
    )
    settings.C_MOVE_FAIL_ON_INCOMPLETE = fail_on_incomplete

    # Act
    try:
        if fail_on_incomplete:
            with pytest.raises(IncompleteFetchError) as error:
                dicom_operator.fetch_series(
                    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
                )
        else:
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        stop()

    # Assert: which image is missing is unknown, so it is not fetched again
    if fail_on_incomplete:
        assert error.value.missing_count == 1
        assert error.value.image_count == 3
        assert error.value.missing_image_uids == []
        assert str(error.value) == (
            f"1 of 3 images of study {ds.StudyInstanceUID} could not be fetched with C-MOVE."
        )
    else:
        assert [log["title"] for log in dicom_operator.get_logs()] == [
            "Some images could not be fetched"
        ]
    assert association_mock.send_c_move.call_count == 1
    assert len(_capped_entries(caplog)) == 1


@pytest.mark.django_db
def test_c_move_reported_count_equal_to_the_list_changes_nothing(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: the C-FIND listed every image the C-MOVE reports
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17959
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17959)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return _c_move_response(1)

    association_mock.send_c_move.side_effect = send_c_move
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, received.append
        )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert received == [ds]
    assert _capped_entries(caplog) == []


SERIES_1 = "1.2.3.4.5.801"
SERIES_2 = "1.2.3.4.5.802"

# The images (SOPInstanceUID, SeriesInstanceUID) a C-MOVE delivers and the count it reports
Move = tuple[list[tuple[str, str]], int | None]


def _setup_without_list(
    settings: Settings,
    mocker: MockerFixture,
    port: int,
    counts: dict[str, int | bytes | None],
    moves: dict[str | None, Move],
    backlog: bool = False,
):
    """A study fetch from a server without IMAGE-level C-FIND. `counts` maps each series of
    the study to the NumberOfSeriesRelatedInstances its SERIES-level C-FIND returns (None if it
    returns none, bytes for the raw value as received). `moves` maps the SeriesInstanceUID of a
    SERIES-level C-MOVE (None for the study C-MOVE) to what it does; other C-MOVEs deliver
    nothing and report nothing. With `backlog`, the images of the study C-MOVE are still in the
    receiver's backlog when it ends.
    Returns the operator, the sample, the C-MOVEs sent (level, series) and a stop function."""
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(settings, mocker, port)
    dicom_operator.server.image_level_find_support = False

    def send_c_find(query_ds: Dataset, *args, **kwargs):
        if query_ds.QueryRetrieveLevel != "SERIES":
            return DicomTestHelper.create_successful_c_find_responses([])
        data = [
            {"SeriesInstanceUID": series_uid, "Modality": ds.Modality}
            | ({"NumberOfSeriesRelatedInstances": count} if isinstance(count, int) else {})
            for series_uid, count in counts.items()
        ]
        responses = list(DicomTestHelper.create_successful_c_find_responses(data))
        for (_, identifier), count in zip(responses, counts.values()):
            if isinstance(count, bytes):
                assert identifier
                tag = Tag("NumberOfSeriesRelatedInstances")
                identifier[tag] = RawDataElement(tag, "IS", len(count), count, 0, True, True)
        return iter(responses)

    association_mock.send_c_find.side_effect = send_c_find
    pending_publishes: list[threading.Thread] = []
    transmit_server, loop = _start_transmit_server(port, before_sync=pending_publishes)
    moved: list[tuple[str, str | None]] = []

    def publish(images: list[tuple[str, str]]):
        for image_uid, series_uid in images:
            metadata = {"SOPInstanceUID": image_uid, "SeriesInstanceUID": series_uid}
            publish = transmit_server.publish_file(ds.StudyInstanceUID, file_path, metadata)
            asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def send_c_move(query_ds: Dataset, *args, **kwargs):
        level = query_ds.QueryRetrieveLevel
        series_uid = query_ds.SeriesInstanceUID if level == "SERIES" else None
        moved.append((level, series_uid))
        images, count = moves.get(series_uid, ([], None))
        if backlog and series_uid is None:
            pending_publishes.append(threading.Timer(0.5, publish, args=[images]))
            pending_publishes[-1].start()
        else:
            publish(images)
        if count is None:
            return DicomTestHelper.create_successful_c_move_response()
        return _c_move_response(count)

    association_mock.send_c_move.side_effect = send_c_move

    def stop():
        for publish_thread in pending_publishes:
            publish_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    return dicom_operator, ds, moved, stop


@pytest.mark.django_db
def test_c_move_without_image_level_find_skips_find_images(
    settings: Settings, mocker: MockerFixture
):
    # Arrange
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17958,
        counts={SERIES_1: 1, SERIES_2: 1},
        moves={None: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_2)], 2)},
    )
    find_images = mocker.spy(dicom_operator, "find_images")
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received.append)
    finally:
        stop()

    # Assert
    find_images.assert_not_called()
    assert len(received) == 2
    assert moved == [("STUDY", None)]


@pytest.mark.django_db
def test_c_move_without_list_refetches_only_the_short_series(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the study C-MOVE, which reports nothing, misses an image of the first series
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17957,
        counts={SERIES_1: 2, SERIES_2: 1},
        moves={
            None: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_2)], None),
            SERIES_1: ([(IMAGE_B, SERIES_1), ("1.2.3.4.5.903", SERIES_1)], 2),
        },
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received.append)
    finally:
        stop()

    # Assert
    assert len(received) == 3
    assert moved == [("STUDY", None), ("SERIES", SERIES_1)]


@pytest.mark.django_db
def test_c_move_without_list_trusts_the_series_move_count(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the series count includes an image the PACS can't send, which its C-MOVE of
    # the series reports
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17956,
        counts={SERIES_1: 3},
        moves={
            None: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_1)], None),
            SERIES_1: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_1)], 2),
        },
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received.append)
    finally:
        stop()

    # Assert: complete after one re-fetch round
    assert len(received) == 2
    assert moved == [("STUDY", None), ("SERIES", SERIES_1)]


@pytest.mark.django_db
def test_c_move_without_list_series_fetch_trusts_the_count_of_its_refetch(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the series count includes an image the PACS can't send, which each C-MOVE of
    # the series reports. As the first one may also have failed for a while, the series is
    # requested once again.
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17953,
        counts={SERIES_1: 3},
        moves={SERIES_1: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_1)], 2)},
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_series(ds.PatientID, ds.StudyInstanceUID, SERIES_1, received.append)
    finally:
        stop()

    # Assert
    assert len(received) == 2
    assert moved == [("SERIES", SERIES_1), ("SERIES", SERIES_1)]


@pytest.mark.django_db
def test_c_move_without_list_empty_success_is_no_count(settings: Settings, mocker: MockerFixture):
    # Arrange: two of the three images of the series arrive, and a busy PACS answers each
    # C-MOVE of the series with success and no sub-operation
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17945,
        counts={SERIES_1: 3},
        moves={SERIES_1: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_1)], 0)},
    )

    # Act
    try:
        with pytest.raises(IncompleteFetchError) as error:
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, SERIES_1, lambda ds: None
            )
    finally:
        stop()

    # Assert: the re-fetches didn't count as reporting the series empty
    assert error.value.missing_count == 1
    assert moved == [("SERIES", SERIES_1)] * (1 + settings.C_MOVE_REFETCH_ATTEMPTS)


@pytest.mark.django_db
def test_c_move_without_any_count_completes_after_one_sync(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: neither the C-FIND nor the C-MOVE reports how many images there are, and the
    # images are still in the receiver's backlog when the C-MOVE ends
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17955,
        counts={SERIES_1: None},
        moves={None: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_1)], None)},
        backlog=True,
    )
    received: list[Dataset] = []

    # Act
    try:
        with caplog.at_level(logging.INFO):
            dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received.append)
    finally:
        stop()

    # Assert
    assert len(received) == 2
    assert moved == [("STUDY", None)]
    assert any("can't be checked" in record.getMessage() for record in caplog.records)


@pytest.mark.django_db
def test_c_move_without_any_count_fails_when_nothing_arrives(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: neither the C-FIND nor the C-MOVE reports how many images there are, as a busy
    # PACS answers the C-MOVE with success and no sub-operation
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings, mocker, 17943, counts={SERIES_1: None}, moves={None: ([], 0)}
    )

    # Act / Assert
    try:
        with pytest.raises(RetriableDicomError, match="Failed to fetch all images"):
            dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, lambda ds: None)
    finally:
        stop()
    assert moved == [("STUDY", None)]


@pytest.mark.django_db
def test_c_move_without_any_count_refetches_a_series_without_images(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: no count, and the study C-MOVE delivers nothing of the second series
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17942,
        counts={SERIES_1: None, SERIES_2: None},
        moves={
            None: ([(IMAGE_B, SERIES_1)], None),
            SERIES_2: ([(IMAGE_C, SERIES_2)], None),
        },
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received.append)
    finally:
        stop()

    # Assert
    assert len(received) == 2
    assert moved == [("STUDY", None), ("SERIES", SERIES_2)]


@pytest.mark.django_db
@pytest.mark.filterwarnings("ignore:Invalid value for VR IS")
def test_c_move_without_list_ignores_an_invalid_count(settings: Settings, mocker: MockerFixture):
    # Arrange: the C-FIND returns a NumberOfSeriesRelatedInstances that isn't a number
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17941,
        counts={SERIES_1: b"many"},
        moves={None: ([(IMAGE_B, SERIES_1)], 1)},
    )
    received: list[Dataset] = []

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, received.append)
    finally:
        stop()

    # Assert
    assert len(received) == 1
    assert moved == [("STUDY", None)]


@pytest.mark.django_db
def test_c_move_without_list_unattributed_shortfall_is_incomplete(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: only the study C-MOVE reports a count, and one image of it never arrives
    dicom_operator, ds, moved, stop = _setup_without_list(
        settings,
        mocker,
        17954,
        counts={SERIES_1: None, SERIES_2: None},
        moves={None: ([(IMAGE_B, SERIES_1), (IMAGE_C, SERIES_2)], 3)},
    )

    # Act
    try:
        with pytest.raises(IncompleteFetchError) as error:
            dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, lambda ds: None)
    finally:
        stop()

    # Assert: which series it belongs to is unknown, so nothing is fetched again
    assert error.value.missing_count == 1
    assert error.value.image_count == 3
    assert moved == [("STUDY", None)]


@pytest.mark.django_db
def test_c_move_refetch_passes_the_activity_to_the_batch(settings: Settings, mocker: MockerFixture):
    # Arrange
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17965, deliver={IMAGE_B, IMAGE_C}
    )
    send_c_move_spy = mocker.spy(dicom_operator.dimse_connector, "_send_c_move")
    fetch_started_at = time.monotonic()

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert: the study C-MOVE and both IMAGE-level C-MOVEs of the re-fetch round watch the
    # same activity, the frames received
    levels = [call.args[0].QueryRetrieveLevel for call in send_c_move_spy.call_args_list]
    assert levels == ["SERIES", "IMAGE", "IMAGE"]
    activities = {call.args[3]() for call in send_c_move_spy.call_args_list}
    assert len(activities) == 1
    assert activities.pop() > fetch_started_at


@pytest.mark.django_db
def test_c_move_study_refetch_requests_each_image_with_its_own_series(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: image B belongs to the series of the sample image, image C to another one
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings,
        mocker,
        17978,
        deliver={IMAGE_B, IMAGE_C},
        images={IMAGE_B: None, IMAGE_C: "1.2.3.4.5.77"},
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1

    # Act
    try:
        dicom_operator.fetch_study(ds.PatientID, ds.StudyInstanceUID, lambda ds: None)
    finally:
        stop()

    # Assert
    assert requested == [
        ("IMAGE", ds.SeriesInstanceUID, IMAGE_B),
        ("IMAGE", "1.2.3.4.5.77", IMAGE_C),
    ]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "attempts, refetched",
    [(0, []), (1, [IMAGE_B, IMAGE_C]), (3, [IMAGE_B, IMAGE_C, IMAGE_C, IMAGE_C])],
)
def test_c_move_refetch_rounds_only_request_images_still_missing(
    settings: Settings, mocker: MockerFixture, attempts: int, refetched: list[str]
):
    # Arrange: image B arrives in the first re-fetch round, image C never
    dicom_operator, ds, requested, stop = _setup_refetch(settings, mocker, 17992, deliver={IMAGE_B})
    settings.C_MOVE_REFETCH_ATTEMPTS = attempts
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert
    assert [image_uid for _, _, image_uid in requested] == refetched


@pytest.mark.django_db
def test_c_move_refetch_round_waits_for_images_arriving_after_its_moves(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the first round already waited the download timeout, the re-fetched images
    # arrive shortly after their C-MOVEs finished
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17981, deliver={IMAGE_B, IMAGE_C, "delayed"}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    settings.C_MOVE_DOWNLOAD_TIMEOUT = 2
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert
    assert len(received) == 3


@pytest.mark.django_db
def test_c_move_refetch_keeps_the_association_of_a_persistent_operator(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: a persistent operator (as mass transfer uses) doesn't close its association
    dicom_operator, ds, _, stop = _setup_refetch(
        settings, mocker, 17980, deliver={IMAGE_B, IMAGE_C}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    dicom_operator.dimse_connector.auto_close = False
    open_connection = mocker.spy(dicom_operator.dimse_connector, "open_connection")

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert: C-FIND, then one C-MOVE association used for the first move and the re-fetch
    assert open_connection.call_count == 2
    assert dicom_operator.dimse_connector.assoc is not None


@pytest.mark.django_db
def test_c_move_refetch_skips_images_that_arrived_meanwhile(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: image C arrives late while image B is fetched again, B never arrives
    dicom_operator, ds, requested, stop = _setup_refetch(settings, mocker, 17983, deliver={"late"})
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert
    assert [image_uid for _, _, image_uid in requested] == [IMAGE_B]
    assert len(received) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("max_missing_percent, refetched", [(70, [IMAGE_B, IMAGE_C]), (60, [])])
def test_c_move_refetch_is_skipped_when_too_many_images_are_missing(
    settings: Settings, mocker: MockerFixture, max_missing_percent: int, refetched: list[str]
):
    # Arrange: two of three images (67 %) are missing after the first C-MOVE
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17984, deliver={IMAGE_B, IMAGE_C}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = max_missing_percent

    # Act
    try:
        with contextlib.suppress(RetriableDicomError):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        stop()

    # Assert
    assert [image_uid for _, _, image_uid in requested] == refetched


@pytest.mark.django_db
def test_c_move_refetch_cap_allows_exactly_the_configured_percentage(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: one of two images (50 %) is missing after the first C-MOVE
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17977, deliver={IMAGE_B}, images={IMAGE_B: None}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = 50

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert
    assert [image_uid for _, _, image_uid in requested] == [IMAGE_B]


@pytest.mark.django_db
def test_c_move_fails_as_a_whole_when_too_many_images_are_missing(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: two of three images (67 %) are missing, more than the cap allows to fetch again;
    # the delivery is broken as a whole, so even a configured warning doesn't apply
    dicom_operator, ds, _, stop = _setup_refetch(settings, mocker, 17979, deliver=set())
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = 60

    # Act
    try:
        with pytest.raises(RetriableDicomError, match="2 of 3 images") as error:
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        stop()

    # Assert: retried as a whole, not an incomplete result after the re-fetch
    assert not isinstance(error.value, IncompleteFetchError)


@pytest.mark.django_db
def test_c_move_refetch_continues_after_a_failing_move_without_retrying_it(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the re-fetch of image B fails, image C arrives
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17991, deliver={IMAGE_C, "fail"}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False
    open_connection = mocker.spy(dicom_operator.dimse_connector, "open_connection")
    received: list[str] = []

    # Act: network retries without their waits
    try:
        with stamina.set_testing(True, attempts=10, cap=True):
            dicom_operator.fetch_series(
                ds.PatientID,
                ds.StudyInstanceUID,
                ds.SeriesInstanceUID,
                lambda ds: received.append(ds.SOPInstanceUID),
            )
    finally:
        stop()

    # Assert: the failing C-MOVE was sent once and the next image still fetched
    assert [image_uid for _, _, image_uid in requested] == [IMAGE_B, IMAGE_C]
    assert len(received) == 2
    # A failure status doesn't end the association: C-FIND, first C-MOVE, re-fetch
    assert open_connection.call_count == 3


@pytest.mark.django_db
@pytest.mark.parametrize("loss", ["lose", "peer abort"])
def test_c_move_refetch_stops_when_the_association_is_lost(
    settings: Settings, mocker: MockerFixture, loss: str
):
    # Arrange: the association is lost while image B is fetched again
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17985, deliver={IMAGE_C, loss}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 2

    # Act / Assert: no further C-MOVEs, the task retry takes over
    try:
        with stamina.set_testing(True, attempts=10, cap=True):
            with pytest.raises(RetriableDicomError, match="association"):
                dicom_operator.fetch_series(
                    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
                )
    finally:
        stop()

    assert [image_uid for _, _, image_uid in requested] == [IMAGE_B]


@pytest.mark.django_db
def test_c_move_fails_when_images_are_still_missing(settings: Settings, mocker: MockerFixture):
    # Arrange: images B and C never arrive
    dicom_operator, ds, _, stop = _setup_refetch(settings, mocker, 17990, deliver=set())
    settings.C_MOVE_REFETCH_ATTEMPTS = 0

    # Act
    try:
        with pytest.raises(IncompleteFetchError, match="2 of 3 images") as error:
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        stop()

    # Assert
    assert error.value.study_uid == ds.StudyInstanceUID
    assert error.value.missing_image_uids == [IMAGE_B, IMAGE_C]
    assert error.value.image_count == 3


@pytest.mark.django_db
def test_c_move_only_warns_about_missing_images_when_configured(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: images B and C never arrive
    dicom_operator, ds, _, stop = _setup_refetch(settings, mocker, 17989, deliver=set())
    settings.C_MOVE_REFETCH_ATTEMPTS = 0
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert
    assert [log["title"] for log in dicom_operator.get_logs()] == [
        "Some images could not be fetched"
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("max_missing_percent", [50, 100])
def test_c_move_does_not_refetch_when_no_image_arrived(
    settings: Settings, mocker: MockerFixture, max_missing_percent: int
):
    # Arrange: the C-MOVE succeeds, but the receiver delivers none of the two images; even
    # a cap that allows any share of missing images doesn't re-fetch all of them
    dicom_operator, association_mock, _, ds = _setup_c_move_operator(settings, mocker, 17986)
    settings.C_MOVE_REFETCH_MAX_MISSING_PERCENT = max_missing_percent
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": IMAGE_B}]
    )
    transmit_server, loop = _start_transmit_server(17986)

    # Act / Assert
    try:
        with pytest.raises(RetriableDicomError, match="Failed to fetch all images"):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Only the first C-MOVE, no IMAGE-level C-MOVE per image of the study
    assert association_mock.send_c_move.call_count == 1


@pytest.mark.django_db
def test_c_move_fails_when_no_image_arrives_even_if_configured_to_warn(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the C-MOVE succeeds, but the receiver never delivers anything
    dicom_operator, association_mock, _, ds = _setup_c_move_operator(settings, mocker, 17988)
    settings.C_MOVE_REFETCH_ATTEMPTS = 0
    settings.C_MOVE_FAIL_ON_INCOMPLETE = False
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17988)

    # Act / Assert
    try:
        with pytest.raises(RetriableDicomError, match="Failed to fetch all images"):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)


def _late_image_entries(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "arrived after the receiver confirmed" in record.getMessage()
    ]


@pytest.mark.django_db
def test_c_move_waits_for_a_receiver_backlog_without_refetching(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: the second image is still in the receiver's backlog for longer than the grace
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17976
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": IMAGE_B}]
    )
    backlog: list[threading.Thread] = []
    transmit_server, loop = _start_transmit_server(17976, before_sync=backlog)

    def publish(image_uid: str):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": image_uid}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def send_c_move(*args, **kwargs):
        publish(ds.SOPInstanceUID)
        backlog.append(threading.Timer(2.5 * settings.C_MOVE_DOWNLOAD_TIMEOUT, publish, [IMAGE_B]))
        backlog[-1].start()
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[str] = []

    # Act
    try:
        with caplog.at_level(logging.INFO):
            dicom_operator.fetch_series(
                ds.PatientID,
                ds.StudyInstanceUID,
                ds.SeriesInstanceUID,
                lambda ds: received.append(ds.SOPInstanceUID),
            )
    finally:
        for publish_thread in backlog:
            publish_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert: no IMAGE-level C-MOVE, the image came from the receiver
    assert len(received) == 2
    assert association_mock.send_c_move.call_count == 1
    assert not _late_image_entries(caplog)


@pytest.mark.django_db
def test_c_move_decision_waits_for_the_sync_after_the_grace(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: image B reaches the receiver during the grace, but the receiver only gets to
    # forward it right before it answers the second sync
    syncs = 0

    async def on_sync(session: FileTransmitSession, token: str) -> bool:
        nonlocal syncs
        syncs += 1
        if syncs == 2:
            metadata = {"SOPInstanceUID": IMAGE_B}
            session.queue_frame(_frame_header(sample_file, metadata), sample_file)
        return True

    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17975, deliver=set(), images={IMAGE_B: None}, on_sync=on_sync
    )
    sample_file = next((Path(settings.BASE_PATH) / "samples" / "dicoms").rglob("*.dcm"))

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
        )
    finally:
        stop()

    # Assert
    assert requested == []


@pytest.mark.django_db
def test_c_move_tolerates_a_pacs_that_sends_after_its_final_response(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: images B and C arrive half a grace after the receiver confirmed the delivery
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17974, deliver={IMAGE_B, IMAGE_C, "after sync"}
    )
    received: list[str] = []

    # Act
    try:
        with caplog.at_level(logging.INFO):
            dicom_operator.fetch_series(
                ds.PatientID,
                ds.StudyInstanceUID,
                ds.SeriesInstanceUID,
                lambda ds: received.append(ds.SOPInstanceUID),
            )
    finally:
        stop()

    # Assert
    assert len(received) == 3
    assert requested == []
    assert len(_late_image_entries(caplog)) == 1


@pytest.mark.django_db
def test_c_move_grace_starts_when_the_receiver_confirmed(settings: Settings, mocker: MockerFixture):
    # Arrange: the confirmation comes only after more than a grace without any image, then the
    # late images arrive within a grace
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17968, deliver={IMAGE_B, IMAGE_C, "after sync", "slow sync"}
    )
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert
    assert len(received) == 3
    assert requested == []


@pytest.mark.django_db
def test_c_move_waits_for_a_slow_callback_instead_of_refetching(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: image B arrives after the confirmation, and handing it over takes longer than
    # the grace
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17967, deliver={IMAGE_B, "after sync"}, images={IMAGE_B: None}
    )
    handed_over: list[str] = []

    def slow_callback(ds: Dataset):
        if handed_over:
            sleep(2 * settings.C_MOVE_DOWNLOAD_TIMEOUT)
        handed_over.append(ds.SOPInstanceUID)

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, slow_callback
        )
    finally:
        stop()

    # Assert
    assert len(handed_over) == 2
    assert requested == []


@pytest.mark.django_db
@pytest.mark.timeout(15)
def test_c_move_ends_when_late_images_stop_coming(settings: Settings, mocker: MockerFixture):
    # Arrange: image B arrives after the confirmation, image C never
    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17973, deliver={IMAGE_B, "after sync"}
    )
    settings.C_MOVE_REFETCH_ATTEMPTS = 1

    # Act
    start = time.monotonic()
    try:
        with pytest.raises(IncompleteFetchError) as error:
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        stop()

    # Assert
    assert error.value.missing_image_uids == [IMAGE_C]
    assert [image_uid for _, _, image_uid in requested] == [IMAGE_C]
    assert time.monotonic() - start < 4 * settings.C_MOVE_DOWNLOAD_TIMEOUT + 2.5


@pytest.mark.django_db
def test_c_move_fails_when_the_receiver_does_not_confirm(settings: Settings, mocker: MockerFixture):
    # Arrange: the receiver never answers the sync request
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17972
    )
    settings.C_MOVE_SYNC_TIMEOUT = 1
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": IMAGE_B}]
    )
    transmit_server, loop = _start_transmit_server(17972, answer_sync=False)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move

    # Act / Assert
    try:
        with pytest.raises(RetriableDicomError, match="did not confirm"):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    assert association_mock.send_c_move.call_count == 1


@pytest.mark.django_db
def test_c_move_sync_wait_counts_duplicates_as_progress(settings: Settings, mocker: MockerFixture):
    # Arrange: duplicates (e.g. of a retried C-MOVE) trickle in ahead of the last missing image,
    # 0.6 s apart, which takes longer than the sync timeout as a whole
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17964
    )
    settings.C_MOVE_SYNC_TIMEOUT = 2
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": IMAGE_B}]
    )
    backlog: list[threading.Thread] = []
    transmit_server, loop = _start_transmit_server(17964, before_sync=backlog)

    def publish(image_uid: str):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": image_uid}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def trickle():
        for image_uid in [ds.SOPInstanceUID] * 4 + [IMAGE_B]:
            sleep(0.6)
            publish(image_uid)

    def send_c_move(*args, **kwargs):
        publish(ds.SOPInstanceUID)
        backlog.append(threading.Thread(target=trickle))
        backlog[-1].start()
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        for publish_thread in backlog:
            publish_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert len(received) == 2
    assert association_mock.send_c_move.call_count == 1


@pytest.mark.django_db
def test_c_move_keeps_waiting_for_the_sync_while_images_arrive(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: four more images trickle in from the receiver's backlog, 0.6 s apart, which
    # takes longer than the sync timeout as a whole
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17971
    )
    settings.C_MOVE_SYNC_TIMEOUT = 2
    trickled = [f"1.2.3.4.5.91{i}" for i in range(4)]
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": uid} for uid in [ds.SOPInstanceUID, *trickled]]
    )
    backlog: list[threading.Thread] = []
    transmit_server, loop = _start_transmit_server(17971, before_sync=backlog)

    def publish(image_uid: str):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": image_uid}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

    def trickle():
        for image_uid in trickled:
            sleep(0.6)
            publish(image_uid)

    def send_c_move(*args, **kwargs):
        publish(ds.SOPInstanceUID)
        backlog.append(threading.Thread(target=trickle))
        backlog[-1].start()
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    received: list[str] = []

    # Act
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        for publish_thread in backlog:
            publish_thread.join()
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)

    # Assert
    assert len(received) == 5
    assert association_mock.send_c_move.call_count == 1


@pytest.mark.django_db
def test_c_move_succeeds_when_the_last_image_arrives_while_a_sync_is_pending(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the receiver forwards the last missing images instead of answering the sync,
    # and the PACS reports them as sent
    async def on_sync(session: FileTransmitSession, token: str) -> bool:
        for image_uid in [IMAGE_B, IMAGE_C]:
            metadata = {"SOPInstanceUID": image_uid}
            session.queue_frame(_frame_header(sample_file, metadata), sample_file)
        return False

    dicom_operator, ds, requested, stop = _setup_refetch(
        settings, mocker, 17970, deliver=set(), on_sync=on_sync, reported=3
    )
    sample_file = next((Path(settings.BASE_PATH) / "samples" / "dicoms").rglob("*.dcm"))
    received: list[str] = []

    # Act
    start = time.monotonic()
    try:
        dicom_operator.fetch_series(
            ds.PatientID,
            ds.StudyInstanceUID,
            ds.SeriesInstanceUID,
            lambda ds: received.append(ds.SOPInstanceUID),
        )
    finally:
        stop()

    # Assert: done without the confirmation, long before the sync timeout
    assert len(received) == 3
    assert requested == []
    assert time.monotonic() - start < settings.C_MOVE_SYNC_TIMEOUT / 2


@pytest.mark.django_db
def test_c_move_reports_a_lost_connection_while_syncing_as_retriable(
    settings: Settings, mocker: MockerFixture
):
    # Arrange: the receiver's connection to the worker breaks when the sync arrives
    async def on_sync(session: FileTransmitSession, token: str) -> bool:
        session._writer.transport.abort()
        return False

    dicom_operator, ds, _, stop = _setup_refetch(
        settings, mocker, 17969, deliver=set(), on_sync=on_sync
    )

    # Act / Assert
    try:
        with pytest.raises(RetriableDicomError, match="Connection to the DICOM receiver failed"):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
    finally:
        stop()


# ---------------------------------------------------------------------------
# DICOMweb (QIDO) find paths and programmatic filtering
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_find_patients_with_qido_and_dedup(mocker: MockerFixture):
    """DICOMweb server: study-level QIDO results are deduplicated to unique patients."""
    operator = create_dicomweb_operator()
    results = [
        _make_result(PatientID="1001", PatientName="Foo^Bar", PatientBirthDate="20000101"),
        _make_result(PatientID="1001", PatientName="Foo^Bar", PatientBirthDate="20000101"),
        _make_result(PatientID="1002", PatientName="Baz^Qux", PatientBirthDate="19900202"),
    ]
    qido_mock = mocker.patch.object(
        operator.dicom_web_connector, "send_qido_rs", return_value=iter(results)
    )

    patients = list(operator.find_patients(QueryDataset.create(PatientName="*")))

    qido_mock.assert_called_once()
    # Query retrieve level is forced to STUDY for QIDO patient emulation
    assert qido_mock.call_args.args[0].QueryRetrieveLevel == "STUDY"
    assert [p.PatientID for p in patients] == ["1001", "1002"]


@pytest.mark.django_db
def test_find_patients_filters_by_birth_date_name_and_sex(mocker: MockerFixture):
    operator = create_dicom_operator()
    results = [
        _make_result(
            PatientID="1", PatientName="Foo^Bar", PatientBirthDate="20000101", PatientSex="M"
        ),  # noqa: E501
        _make_result(
            PatientID="2", PatientName="Foo^Baz", PatientBirthDate="20000101", PatientSex="M"
        ),  # noqa: E501
        _make_result(
            PatientID="3", PatientName="Foo^Bar", PatientBirthDate="19991231", PatientSex="M"
        ),  # noqa: E501
        _make_result(
            PatientID="4", PatientName="Foo^Bar", PatientBirthDate="20000101", PatientSex="F"
        ),  # noqa: E501
    ]
    mocker.patch.object(operator.dimse_connector, "send_c_find", return_value=iter(results))

    # PatientSex is not a `create()` kwarg, so build the query dataset directly.
    query_ds = Dataset()
    query_ds.PatientName = "Foo^Bar"
    query_ds.PatientBirthDate = "20000101"
    query_ds.PatientSex = "M"
    query = QueryDataset(query_ds)
    patients = list(operator.find_patients(query))

    # Only patient 1 matches all three filters
    assert [p.PatientID for p in patients] == ["1"]


@pytest.mark.django_db
def test_find_patients_raises_when_no_method_supported(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.server.patient_root_find_support = False
    operator.server.study_root_find_support = False
    operator.server.dicomweb_qido_support = False

    with pytest.raises(DicomError, match="No supported method to find patients"):
        list(operator.find_patients(QueryDataset.create(PatientID="1")))


@pytest.mark.django_db
def test_find_studies_with_qido_filters_description_and_modalities(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    results = [
        _make_result(
            PatientID="1",
            StudyInstanceUID="1.1",
            StudyDescription="Brain CT",
            ModalitiesInStudy=["CT"],
        ),
        _make_result(
            PatientID="1",
            StudyInstanceUID="1.2",
            StudyDescription="Chest XR",
            ModalitiesInStudy=["XR"],
        ),
    ]
    qido_mock = mocker.patch.object(
        operator.dicom_web_connector, "send_qido_rs", return_value=iter(results)
    )

    query = QueryDataset.create(StudyDescription="Brain*", ModalitiesInStudy="CT")
    studies = list(operator.find_studies(query))

    qido_mock.assert_called_once()
    assert [s.StudyInstanceUID for s in studies] == ["1.1"]


@pytest.mark.django_db
def test_find_studies_raises_when_no_method_supported(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.server.patient_root_find_support = False
    operator.server.study_root_find_support = False
    operator.server.dicomweb_qido_support = False

    with pytest.raises(DicomError, match="No supported method to find studies"):
        list(operator.find_studies(QueryDataset.create(PatientID="1")))


@pytest.mark.django_db
# "1.*" is an intentionally invalid (wildcard) StudyInstanceUID used to assert it
# is rejected; pydicom's VR validation warns on it, which is expected here.
@pytest.mark.filterwarnings("ignore:Invalid value for VR UI:UserWarning")
def test_find_series_requires_valid_study_uid():
    operator = create_dicom_operator()

    with pytest.raises(DicomError, match="valid StudyInstanceUID is required"):
        list(operator.find_series(QueryDataset.create(PatientID="1")))

    with pytest.raises(DicomError, match="valid StudyInstanceUID is required"):
        list(operator.find_series(QueryDataset.create(PatientID="1", StudyInstanceUID="1.*")))


@pytest.mark.django_db
def test_find_series_patient_root_requires_patient_id(mocker: MockerFixture):
    """With only patient root support, querying series without a PatientID raises."""
    operator = create_dicom_operator()
    operator.server.study_root_find_support = False
    operator.server.patient_root_find_support = True

    with pytest.raises(DicomError, match="PatientID is required for querying series"):
        list(operator.find_series(QueryDataset.create(StudyInstanceUID="1.123")))


@pytest.mark.django_db
def test_find_series_filters_number_modality_and_description(mocker: MockerFixture):
    operator = create_dicom_operator()
    results = [
        _make_result(
            SeriesInstanceUID="1.2.3.1", SeriesNumber=1, Modality="CT", SeriesDescription="Axial"
        ),
        _make_result(
            SeriesInstanceUID="1.2.3.2", SeriesNumber=2, Modality="CT", SeriesDescription="Axial"
        ),
        _make_result(
            SeriesInstanceUID="1.2.3.3", SeriesNumber=1, Modality="MR", SeriesDescription="Axial"
        ),
        _make_result(
            SeriesInstanceUID="1.2.3.4", SeriesNumber=1, Modality="CT", SeriesDescription="Sagittal"
        ),
    ]
    mocker.patch.object(operator.dimse_connector, "send_c_find", return_value=iter(results))

    query = QueryDataset.create(
        PatientID="1",
        StudyInstanceUID="1.123",
        SeriesNumber=1,
        Modality="CT",
        SeriesDescription="Axial",
    )
    series = list(operator.find_series(query))

    assert [s.SeriesInstanceUID for s in series] == ["1.2.3.1"]


@pytest.mark.django_db
def test_find_series_uses_qido_when_only_dicomweb(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    results = [_make_result(SeriesInstanceUID="1.2.3.1", PatientID="1", StudyInstanceUID="1.123")]
    qido_mock = mocker.patch.object(
        operator.dicom_web_connector, "send_qido_rs", return_value=iter(results)
    )

    series = list(
        operator.find_series(QueryDataset.create(PatientID="1", StudyInstanceUID="1.123"))
    )

    qido_mock.assert_called_once()
    assert series[0].SeriesInstanceUID == "1.2.3.1"


@pytest.mark.django_db
def test_find_images_requires_valid_study_and_series_uid():
    operator = create_dicom_operator()

    with pytest.raises(DicomError, match="valid StudyInstanceUID is required"):
        list(operator.find_images(QueryDataset.create(PatientID="1", SeriesInstanceUID="1.2.3.1")))

    with pytest.raises(DicomError, match="valid SeriesInstanceUID is required"):
        list(operator.find_images(QueryDataset.create(PatientID="1", StudyInstanceUID="1.123")))


@pytest.mark.django_db
def test_find_images_patient_root_requires_patient_id(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.server.study_root_find_support = False
    operator.server.patient_root_find_support = True

    with pytest.raises(DicomError, match="PatientID is required for querying images"):
        list(
            operator.find_images(
                QueryDataset.create(StudyInstanceUID="1.123", SeriesInstanceUID="1.2.3.1")
            )
        )


@pytest.mark.django_db
def test_find_images_with_c_find(mocker: MockerFixture):
    operator = create_dicom_operator()
    results = [_make_result(SOPInstanceUID="1.2.4.1"), _make_result(SOPInstanceUID="1.2.4.2")]
    find_mock = mocker.patch.object(
        operator.dimse_connector, "send_c_find", return_value=iter(results)
    )

    images = list(
        operator.find_images(
            QueryDataset.create(
                PatientID="1", StudyInstanceUID="1.123", SeriesInstanceUID="1.2.3.1"
            )
        )
    )

    find_mock.assert_called_once()
    assert [i.SOPInstanceUID for i in images] == ["1.2.4.1", "1.2.4.2"]


@pytest.mark.django_db
def test_find_images_with_qido(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    results = [_make_result(SOPInstanceUID="1.2.4.1")]
    qido_mock = mocker.patch.object(
        operator.dicom_web_connector, "send_qido_rs", return_value=iter(results)
    )

    images = list(
        operator.find_images(
            QueryDataset.create(
                PatientID="1", StudyInstanceUID="1.123", SeriesInstanceUID="1.2.3.1"
            )
        )
    )

    qido_mock.assert_called_once()
    assert images[0].SOPInstanceUID == "1.2.4.1"


@pytest.mark.django_db
def test_find_images_raises_when_no_method_supported(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.server.patient_root_find_support = False
    operator.server.study_root_find_support = False
    operator.server.dicomweb_qido_support = False

    with pytest.raises(DicomError, match="No supported method to find images"):
        list(
            operator.find_images(
                QueryDataset.create(
                    PatientID="1", StudyInstanceUID="1.123", SeriesInstanceUID="1.2.3.1"
                )
            )
        )


# ---------------------------------------------------------------------------
# fetch_* dispatch (WADO preferred) and "no supported method" errors
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_fetch_study_prefers_wado(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    image = Dataset()
    image.SOPInstanceUID = "1.2.4.1"
    wado_mock = mocker.patch.object(
        operator.dicom_web_connector, "send_wado_rs", return_value=(ds for ds in [image])
    )

    received: list[Dataset] = []
    operator.fetch_study("1", "1.123", received.append)

    wado_mock.assert_called_once()
    assert received[0].SOPInstanceUID == "1.2.4.1"


@pytest.mark.django_db
def test_fetch_study_raises_when_no_method(mocker: MockerFixture):
    operator = create_dicom_operator()
    for attr in (
        "dicomweb_wado_support",
        "patient_root_get_support",
        "study_root_get_support",
        "patient_root_move_support",
        "study_root_move_support",
    ):
        setattr(operator.server, attr, False)

    with pytest.raises(DicomError, match="No supported method to fetch a study"):
        operator.fetch_study("1", "1.123", lambda ds: None)


@pytest.mark.django_db
def test_fetch_series_raises_when_no_method(mocker: MockerFixture):
    operator = create_dicom_operator()
    for attr in (
        "dicomweb_wado_support",
        "patient_root_get_support",
        "study_root_get_support",
        "patient_root_move_support",
        "study_root_move_support",
    ):
        setattr(operator.server, attr, False)

    with pytest.raises(DicomError, match="No supported method to fetch a series"):
        operator.fetch_series("1", "1.123", "1.2.3.1", lambda ds: None)


@pytest.mark.django_db
def test_fetch_image_prefers_wado(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    image = Dataset()
    image.SOPInstanceUID = "1.2.4.1"
    wado_mock = mocker.patch.object(
        operator.dicom_web_connector, "send_wado_rs", return_value=(ds for ds in [image])
    )

    received: list[Dataset] = []
    operator.fetch_image("1", "1.123", "1.2.3.1", "1.2.4.1", received.append)

    wado_mock.assert_called_once()
    assert received[0].SOPInstanceUID == "1.2.4.1"


@pytest.mark.django_db
def test_fetch_image_raises_when_no_method(mocker: MockerFixture):
    operator = create_dicom_operator()
    for attr in (
        "dicomweb_wado_support",
        "patient_root_get_support",
        "study_root_get_support",
        "patient_root_move_support",
        "study_root_move_support",
    ):
        setattr(operator.server, attr, False)

    with pytest.raises(DicomError, match="No supported method to fetch an image"):
        operator.fetch_image("1", "1.123", "1.2.3.1", "1.2.4.1", lambda ds: None)


# ---------------------------------------------------------------------------
# upload_images
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_upload_images_uses_c_store(mocker: MockerFixture):
    operator = create_dicom_operator()
    store_mock = mocker.patch.object(operator.dimse_connector, "send_c_store")
    datasets = [Dataset()]

    operator.upload_images(datasets)

    store_mock.assert_called_once_with(datasets)


@pytest.mark.django_db
def test_upload_images_uses_stow_when_only_dicomweb(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    stow_mock = mocker.patch.object(operator.dicom_web_connector, "send_stow_rs")
    datasets = [Dataset()]

    operator.upload_images(datasets)

    stow_mock.assert_called_once_with(datasets)


@pytest.mark.django_db
def test_upload_images_raises_when_no_method(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.server.store_scp_support = False
    operator.server.dicomweb_stow_support = False

    with pytest.raises(DicomError, match="No supported method to upload images"):
        operator.upload_images([Dataset()])


# ---------------------------------------------------------------------------
# move_study / move_series
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_move_study_sends_c_move(mocker: MockerFixture):
    operator = create_dicom_operator()
    move_mock = mocker.patch.object(operator.dimse_connector, "send_c_move")

    operator.move_study("1", "1.123", "DEST_AE")

    move_mock.assert_called_once()
    query, dest = move_mock.call_args.args
    assert query.QueryRetrieveLevel == "STUDY"
    assert query.StudyInstanceUID == "1.123"
    assert dest == "DEST_AE"


@pytest.mark.django_db
def test_move_study_raises_when_unsupported():
    operator = create_dicom_operator()
    operator.server.patient_root_move_support = False
    operator.server.study_root_move_support = False

    with pytest.raises(DicomError, match="does not support moving a study"):
        operator.move_study("1", "1.123", "DEST_AE")


@pytest.mark.django_db
def test_move_series_sends_c_move(mocker: MockerFixture):
    operator = create_dicom_operator()
    move_mock = mocker.patch.object(operator.dimse_connector, "send_c_move")

    operator.move_series("1", "1.123", "1.2.3.1", "DEST_AE")

    move_mock.assert_called_once()
    query, dest = move_mock.call_args.args
    assert query.QueryRetrieveLevel == "SERIES"
    assert query.SeriesInstanceUID == "1.2.3.1"
    assert dest == "DEST_AE"


@pytest.mark.django_db
def test_move_series_raises_when_unsupported():
    operator = create_dicom_operator()
    operator.server.patient_root_move_support = False
    operator.server.study_root_move_support = False

    with pytest.raises(DicomError, match="does not support moving a series"):
        operator.move_series("1", "1.123", "1.2.3.1", "DEST_AE")


# ---------------------------------------------------------------------------
# _fetch_images_with_c_get store handler (success + error abort path)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_fetch_with_c_get_store_handler_success(mocker: MockerFixture):
    """The store handler invokes the callback and returns the success status code."""
    operator = create_dicom_operator()
    captured: dict = {}

    def fake_send_c_get(query, store_handler, store_errors, *args, **kwargs):
        # Simulate pynetdicom firing the store handler with one event
        event = mocker.MagicMock()
        ds = Dataset()
        ds.SOPInstanceUID = "1.2.4.1"
        event.dataset = ds
        event.file_meta = Dataset()
        captured["rc"] = store_handler(event, store_errors)

    mocker.patch.object(operator.dimse_connector, "send_c_get", side_effect=fake_send_c_get)

    received: list[Dataset] = []
    operator.fetch_series("1", "1.123", "1.2.3.1", received.append)

    assert captured["rc"] == 0x0000
    assert received[0].SOPInstanceUID == "1.2.4.1"


@pytest.mark.django_db
def test_fetch_with_c_get_store_handler_error_aborts_and_raises(mocker: MockerFixture):
    """A failing callback records the error, aborts the association, returns 0xA702,
    and the collected error is re-raised after send_c_get returns."""
    operator = create_dicom_operator()
    abort_mock = mocker.patch.object(operator.dimse_connector, "abort_connection")

    def bad_callback(ds: Dataset) -> None:
        raise ValueError("boom")

    def fake_send_c_get(query, store_handler, store_errors, *args, **kwargs):
        event = mocker.MagicMock()
        ds = Dataset()
        ds.SOPInstanceUID = "1.2.4.1"
        event.dataset = ds
        event.file_meta = Dataset()
        rc = store_handler(event, store_errors)
        assert rc == 0xA702
        event.assoc.abort.assert_called_once()

    mocker.patch.object(operator.dimse_connector, "send_c_get", side_effect=fake_send_c_get)

    with pytest.raises(DicomError, match="Failed to handle image"):
        operator.fetch_series("1", "1.123", "1.2.3.1", bad_callback)

    abort_mock.assert_called_once()


# ---------------------------------------------------------------------------
# _handle_fetched_image error mapping
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_handle_fetched_image_out_of_space(mocker: MockerFixture):
    operator = create_dicom_operator()
    ds = Dataset()
    ds.SOPInstanceUID = "1.2.4.1"

    def callback(_ds: Dataset) -> None:
        err = OSError("no space")
        err.errno = errno.ENOSPC
        err.filename = "/tmp/out.dcm"
        raise err

    with pytest.raises(DicomError, match="Out of disk space"):
        operator._handle_fetched_image(ds, callback)


@pytest.mark.django_db
def test_handle_fetched_image_generic_error(mocker: MockerFixture):
    operator = create_dicom_operator()
    ds = Dataset()
    ds.SOPInstanceUID = "1.2.4.1"

    def callback(_ds: Dataset) -> None:
        raise RuntimeError("unexpected")

    with pytest.raises(DicomError, match="Failed to handle image '1.2.4.1'"):
        operator._handle_fetched_image(ds, callback)


# ---------------------------------------------------------------------------
# get_logs / close / abort
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_get_logs_aggregates_connector_logs(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.dimse_connector.logs = [{"level": "Warning", "title": "a", "message": "m1"}]
    operator.dicom_web_connector.logs = [{"level": "Warning", "title": "b", "message": "m2"}]
    operator.logs = [{"level": "Warning", "title": "c", "message": "m3"}]

    logs = operator.get_logs()

    assert [log["message"] for log in logs] == ["m1", "m2", "m3"]


@pytest.mark.django_db
def test_close_releases_open_association(mocker: MockerFixture):
    operator = create_dicom_operator()
    close_mock = mocker.patch.object(operator.dimse_connector, "close_connection")
    operator.dimse_connector.assoc = create_association_mock()

    operator.close()

    close_mock.assert_called_once()


@pytest.mark.django_db
def test_close_swallows_errors(mocker: MockerFixture):
    operator = create_dicom_operator()
    operator.dimse_connector.assoc = create_association_mock()
    mocker.patch.object(
        operator.dimse_connector, "close_connection", side_effect=RuntimeError("fail")
    )

    # Should not raise
    operator.close()


@pytest.mark.django_db
def test_abort_aborts_both_connectors(mocker: MockerFixture):
    operator = create_dicom_operator()
    dimse_abort = mocker.patch.object(operator.dimse_connector, "abort")
    web_abort = mocker.patch.object(operator.dicom_web_connector, "abort")

    operator.abort()

    dimse_abort.assert_called_once()
    web_abort.assert_called_once()


@pytest.mark.django_db
def test_abort_stops_a_c_get_without_retrying_it(
    mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: a PACS that would send ten images
    operator = create_dicom_operator()
    association_mock = create_association_mock()
    mocker.patch("adit.core.utils.dimse_connector.AE.associate", return_value=association_mock)
    sent: list[int] = []

    def send_c_get(*args, **kwargs):
        store_handler, [store_errors] = association_mock.bind.call_args.args[1:]
        for index in range(10):
            event = mocker.MagicMock()
            event.dataset = Dataset()
            event.dataset.SOPInstanceUID = f"1.2.4.{index}"
            event.file_meta = FileMetaDataset()
            sent.append(index)
            if store_handler(event, store_errors) != 0x0000:
                # What pynetdicom returns once the association is aborted
                yield Dataset(), None
                return
        yield from DicomTestHelper.create_successful_c_get_response()

    association_mock.send_c_get.side_effect = send_c_get
    received: list[str] = []

    def callback(ds: Dataset) -> None:
        received.append(ds.SOPInstanceUID)
        if len(received) == 2:
            operator.abort()

    # Act
    with stamina.set_testing(True, attempts=5):
        with pytest.raises(OperationAbortedError):
            operator.fetch_series("1", "1.123", "1.2.3.1", callback)

    # Assert
    assert received == ["1.2.4.0", "1.2.4.1"]
    assert sent == [0, 1, 2]
    assert association_mock.send_c_get.call_count == 1
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


@pytest.mark.django_db
def test_abort_stops_a_wado_rs_fetch_and_closes_the_response(mocker: MockerFixture):
    operator = create_dicomweb_operator()
    sent: list[int] = []
    closed = threading.Event()

    def iter_study(study_uid: str):
        try:
            for index in range(10):
                sent.append(index)
                ds = Dataset()
                ds.SOPInstanceUID = f"1.2.4.{index}"
                yield ds
        finally:
            closed.set()

    client = mocker.patch("adit.core.utils.dicom_web_connector.DICOMwebClient").return_value
    client.iter_study.side_effect = iter_study

    with stamina.set_testing(True, attempts=5):
        # The error keeps the frames of the fetch alive, so only an explicit close ends the
        # response
        with pytest.raises(OperationAbortedError) as error:
            operator.fetch_study("1", "1.123", lambda ds: operator.abort())
        assert error.value and closed.is_set()

    assert sent == [0, 1]
    assert client.iter_study.call_count == 1


@pytest.mark.django_db
def test_abort_stops_a_c_move_without_retrying_it(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: the PACS sent the first of two images and keeps the C-MOVE open
    dicom_operator, association_mock, file_path, ds = _setup_c_move_operator(
        settings, mocker, 17930
    )
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}, {"SOPInstanceUID": IMAGE_B}]
    )
    transmit_server, loop = _start_transmit_server(17930)

    def send_c_move(*args, **kwargs):
        publish = transmit_server.publish_file(
            ds.StudyInstanceUID, file_path, {"SOPInstanceUID": ds.SOPInstanceUID}
        )
        asyncio.run_coroutine_threadsafe(publish, loop).result(timeout=5)

        # Like pynetdicom, which waits for the next response in this queue
        assert association_mock.dimse.msg_queue.get(timeout=10) == (None, None)
        yield Dataset(), None

    association_mock.send_c_move.side_effect = send_c_move
    aborts: list[threading.Thread] = []

    def callback(ds: Dataset) -> None:
        aborts.append(threading.Thread(target=dicom_operator.abort))
        aborts[-1].start()

    # Act
    try:
        with stamina.set_testing(True, attempts=5):
            with pytest.raises(OperationAbortedError):
                dicom_operator.fetch_series(
                    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, callback
                )
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)
        for abort in aborts:
            abort.join()

    # Assert
    assert len(aborts) == 1
    assert association_mock.send_c_move.call_count == 1
    assert "were not received" not in caplog.text


@pytest.mark.django_db
def test_abort_ends_the_wait_for_images_of_a_finished_c_move(
    settings: Settings, mocker: MockerFixture, caplog: pytest.LogCaptureFixture
):
    # Arrange: the C-MOVE succeeds, but its image never arrives
    dicom_operator, association_mock, _, ds = _setup_c_move_operator(settings, mocker, 17931)
    settings.C_MOVE_DOWNLOAD_TIMEOUT = 20
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    transmit_server, loop = _start_transmit_server(17931)
    aborts: list[threading.Timer] = []

    def send_c_move(*args, **kwargs):
        aborts.append(threading.Timer(1, dicom_operator.abort))
        aborts[-1].start()
        return DicomTestHelper.create_successful_c_move_response()

    association_mock.send_c_move.side_effect = send_c_move
    started_at = time.monotonic()

    # Act
    try:
        with pytest.raises(OperationAbortedError):
            dicom_operator.fetch_series(
                ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
            )
        elapsed = time.monotonic() - started_at
    finally:
        asyncio.run_coroutine_threadsafe(transmit_server.stop(), loop).result(timeout=5)
        for abort in aborts:
            abort.join()

    # Assert
    assert elapsed < 10
    assert association_mock.send_c_move.call_count == 1
    assert "were not received" not in caplog.text


@pytest.mark.django_db
def test_abort_ends_the_wait_for_the_subscription(settings: Settings, mocker: MockerFixture):
    # Arrange: the receiver accepts the connection, but never acknowledges the subscription
    dicom_operator, association_mock, _, ds = _setup_c_move_operator(settings, mocker, 17932)
    settings.C_MOVE_SUBSCRIBE_TIMEOUT = 20
    association_mock.send_c_find.return_value = DicomTestHelper.create_successful_c_find_responses(
        [{"SOPInstanceUID": ds.SOPInstanceUID}]
    )
    abort = threading.Timer(1, dicom_operator.abort)
    started_at = time.monotonic()

    # Act
    with socket.create_server(("127.0.0.1", 17932)):
        abort.start()
        try:
            with pytest.raises(OperationAbortedError):
                dicom_operator.fetch_series(
                    ds.PatientID, ds.StudyInstanceUID, ds.SeriesInstanceUID, lambda ds: None
                )
            elapsed = time.monotonic() - started_at
        finally:
            abort.join()

    # Assert
    assert elapsed < 10
    association_mock.send_c_move.assert_not_called()
