import asyncio
import threading
from datetime import date, time
from functools import partial
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from adit_radis_shared.common.utils.testing_helpers import (
    add_permission,
    add_user_to_group,
)
from asgiref.sync import async_to_sync
from django.db import close_old_connections, connections
from django.test.client import AsyncRequestFactory
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian
from pytest_mock import MockerFixture
from rest_framework.exceptions import NotFound

from adit.core.factories import DicomServerFactory
from adit.core.types import StudyParams
from adit.core.utils.auth_utils import grant_access
from adit.core.utils.dicom_dataset import ResultDataset
from adit.selective_transfer.utils.dicom_downloader import DicomDownloader
from adit.selective_transfer.utils.testing_helpers import create_selective_transfer_group
from adit.selective_transfer.views import selective_transfer_download_study_view


def _series(series_uid: str, modality: str) -> ResultDataset:
    ds = Dataset()
    ds.SeriesInstanceUID = series_uid
    ds.SeriesNumber = 1
    ds.Modality = modality
    return ResultDataset(ds)


def _image(instance_number: int) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = f"1.2.3.4.{instance_number}"
    ds.StudyInstanceUID = "1.2.3"
    ds.SeriesInstanceUID = "1.2.3.4"
    ds.SeriesNumber = 1
    ds.SeriesDescription = "Test"
    ds.Modality = "CT"
    ds.PatientID = "1001"
    return ds


@pytest.fixture
def arf():
    return AsyncRequestFactory()


def _build_download_request(arf, user, server_id, patient_id, study_uid, query_params=None):
    path = f"/selective-transfer/download/{server_id}/{patient_id}/{study_uid}/"
    request = arf.get(path, query_params or {})
    request.user = user

    async def _auser():
        return user

    request.auser = _auser
    request.session = {}
    return request


@pytest.fixture(autouse=True)
def close_db_connections():
    close_old_connections()  # clear any inherited handles
    try:
        yield
    finally:
        close_old_connections()
        connections.close_all()  # release the connection this test opened


@pytest.fixture
def user_with_download_rights(db):
    user = UserFactory(is_active=True)
    group = create_selective_transfer_group()
    add_user_to_group(user, group)
    add_permission(group, "selective_transfer", "can_download_study")
    return user


@pytest.mark.django_db(transaction=True)
def test_download_with_invalid_server_returns_404(arf, user_with_download_rights, monkeypatch):
    server_id = 123456789
    patient_id = 1001
    study_uid = "1.2.840.113845.11.1000000001951524609.20200705182951.2689481"

    request = _build_download_request(
        arf,
        user_with_download_rights,
        server_id=f"{server_id}",
        patient_id=f"{patient_id}",
        study_uid=f"{study_uid}",
        query_params={"study_date": "20240101", "study_time": "010203"},
    )

    class EarlyFailingDownloader:
        def __init__(self, server_id):
            self.server_id = server_id

        def download_study(self, *, user, patient_id, study_uid, study_params, download_folder):
            async def _stream():
                yield b""

            return _stream()

        async def wait_until_ready(self):
            raise NotFound("Invalid DICOM server.")

    monkeypatch.setattr("adit.selective_transfer.views.DicomDownloader", EarlyFailingDownloader)

    response = async_to_sync(selective_transfer_download_study_view)(
        request, server_id=f"{server_id}", patient_id=f"{patient_id}", study_uid=f"{study_uid}"
    )

    assert response.status_code == 404
    assert "Invalid DICOM server." in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_fetch_put_study_excludes_modalities_when_pseudonymizing(
    user_with_download_rights, mocker: MockerFixture
):
    # When pseudonymizing, the downloader transfers on the series level and must
    # skip modalities in settings.EXCLUDE_MODALITIES (PR,SR in the test env), so an
    # SR series is never fetched while the CT series is.
    user = user_with_download_rights
    server = DicomServerFactory.create()
    grant_access(user.active_group, server, source=True)

    operator_mock = mocker.patch(
        "adit.selective_transfer.utils.dicom_downloader.DicomOperator"
    ).return_value
    operator_mock.find_series.return_value = iter(
        [_series("1.2.840.1", "CT"), _series("1.2.840.2", "SR")]
    )

    downloader = DicomDownloader(server_id=str(server.pk))
    # The loop is only touched inside the per-image callback, which never runs
    # here because the operator (and thus fetch_series) is mocked. A mock loop
    # avoids creating/closing a real event loop and polluting global asyncio state.
    downloader._fetch_put_study(
        user=user,
        patient_id="1001",
        study_uid="1.2.3",
        pseudonymize=True,
        modifier=partial(lambda ds: None),
        loop=mocker.MagicMock(),
    )

    fetched_series = [call.args[2] for call in operator_mock.fetch_series.call_args_list]
    assert fetched_series == ["1.2.840.1"]
    operator_mock.fetch_study.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_fetch_put_study_rechecks_access_and_raises_not_found(
    user_with_download_rights, mocker: MockerFixture
):
    # The download re-checks server access at fetch time. A server the user's active
    # group cannot access as a source must yield NotFound and never touch the PACS.
    user = user_with_download_rights
    server = DicomServerFactory.create()  # not granted -> inaccessible

    operator_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomOperator")

    downloader = DicomDownloader(server_id=str(server.pk))
    with pytest.raises(NotFound, match=r"Invalid DICOM server\."):
        downloader._fetch_put_study(
            user=user,
            patient_id="1001",
            study_uid="1.2.3",
            pseudonymize=False,
            modifier=partial(lambda ds: None),
            loop=mocker.MagicMock(),
        )

    # No operator/PACS interaction may happen for an inaccessible server.
    operator_cls.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_fetch_put_study_fetches_whole_study_without_pseudonym(
    user_with_download_rights, mocker: MockerFixture
):
    # Without pseudonymization the whole study is fetched in one go (no per-series
    # modality filtering).
    user = user_with_download_rights
    server = DicomServerFactory.create()
    grant_access(user.active_group, server, source=True)

    operator_mock = mocker.patch(
        "adit.selective_transfer.utils.dicom_downloader.DicomOperator"
    ).return_value

    downloader = DicomDownloader(server_id=str(server.pk))
    downloader._fetch_put_study(
        user=user,
        patient_id="1001",
        study_uid="1.2.3",
        pseudonymize=False,
        modifier=partial(lambda ds: None),
        loop=mocker.MagicMock(),
    )

    operator_mock.fetch_study.assert_called_once()
    operator_mock.find_series.assert_not_called()
    operator_mock.fetch_series.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("salt", "same_uids"), [("my-salt", True), ("", False)])
async def test_retrieve_study_pseudonymizes_alike_only_with_salt(
    mocker: MockerFixture, settings, salt: str, same_uids: bool
):
    settings.PSEUDONYMIZATION_SALT = salt
    study_params: StudyParams = {
        "study_date": date(2019, 9, 23),
        "study_time": time(8, 0),
        "study_modalities": ["CT"],
        "pseudonym": "PSEUDO1",
        "trial_protocol_id": None,
        "trial_protocol_name": None,
    }

    async def download() -> Dataset:
        downloader = DicomDownloader(server_id="1")
        fetch_put_study = mocker.patch.object(downloader, "_fetch_put_study")
        await downloader.retrieve_study(
            user=mocker.MagicMock(),
            patient_id="1001",
            study_uid="1.2.3.4",
            study_params=study_params,
        )
        await asyncio.gather(*downloader._tasks)

        ds = Dataset()
        ds.StudyInstanceUID = "1.2.3.4"
        ds.SeriesInstanceUID = "1.2.3.4.5"
        ds.SOPInstanceUID = "1.2.3.4.5.6"
        ds.file_meta = FileMetaDataset()
        fetch_put_study.call_args.kwargs["modifier"](ds)
        return ds

    first = await download()
    second = await download()

    assert first.StudyInstanceUID != "1.2.3.4"
    assert (first.StudyInstanceUID == second.StudyInstanceUID) is same_uids
    assert (first.SeriesInstanceUID == second.SeriesInstanceUID) is same_uids
    assert (first.SOPInstanceUID == second.SOPInstanceUID) is same_uids


def _start_download(downloader: DicomDownloader, mocker: MockerFixture):
    return downloader.download_study(
        user=mocker.MagicMock(),
        patient_id="1001",
        study_uid="1.2.3",
        study_params={
            "pseudonym": "",
            "trial_protocol_id": "",
            "trial_protocol_name": "",
            "study_date": date(2024, 1, 1),
            "study_time": time(1, 2, 3),
            "study_modalities": ["CT"],
        },
        download_folder=Path("download"),
    )


@pytest.mark.asyncio
async def test_download_contains_all_images_when_fetching_is_faster_than_zipping(
    mocker: MockerFixture,
):
    image_count = 1500
    all_fetched = threading.Event()

    def fetch_study(patient_id, study_uid, callback):
        for i in range(1, image_count + 1):
            callback(_image(i))
        all_fetched.set()

    mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomServer")
    operator_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomOperator")
    operator_cls.return_value.fetch_study.side_effect = fetch_study

    downloader = DicomDownloader(server_id="1")
    stream = _start_download(downloader, mocker)
    # Zipping only starts with wait_until_ready, so all images are waiting in the queue by then
    assert await asyncio.to_thread(all_fetched.wait, 30)
    await downloader.wait_until_ready()
    content = b"".join([chunk async for chunk in stream])

    names = ZipFile(BytesIO(content)).namelist()
    assert len(set(names)) == image_count
    assert not any("error.txt" in name for name in names)


@pytest.mark.asyncio
async def test_download_contains_all_images_when_fetching_ends_at_once(mocker: MockerFixture):
    def fetch_study(patient_id, study_uid, callback):
        for i in range(1, 11):
            callback(_image(i))

    def run_at_once(func, thread_sensitive):
        async def call(**kwargs):
            return func(**kwargs)

        return call

    mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomServer")
    operator_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomOperator")
    operator_cls.return_value.fetch_study.side_effect = fetch_study
    # The fetch is done before the task that waits for its end has started
    mocker.patch("adit.selective_transfer.utils.dicom_downloader.sync_to_async", run_at_once)

    downloader = DicomDownloader(server_id="1")
    stream = _start_download(downloader, mocker)
    await downloader.wait_until_ready()
    content = b"".join([chunk async for chunk in stream])

    names = ZipFile(BytesIO(content)).namelist()
    assert len(names) == 10
    assert not any("error.txt" in name for name in names)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_started", [True, False])
async def test_aborted_download_keeps_no_images(mocker: MockerFixture, has_started: bool):
    aborted = threading.Event()
    all_fetched = threading.Event()

    def fetch_study(patient_id, study_uid, callback):
        if has_started:
            for i in range(1, 11):
                callback(_image(i))
        aborted.wait(30)
        for i in range(11, 21):
            callback(_image(i))
        all_fetched.set()

    mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomServer")
    operator_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomOperator")
    operator_cls.return_value.fetch_study.side_effect = fetch_study
    operator_cls.return_value.abort.side_effect = aborted.set

    downloader = DicomDownloader(server_id="1")
    stream = _start_download(downloader, mocker)
    try:
        if has_started:
            await downloader.wait_until_ready()
            await anext(stream)
            await stream.aclose()
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(downloader.wait_until_ready(), 0.1)
        assert await asyncio.to_thread(aborted.wait, 5), "The fetch was not aborted."
    finally:
        aborted.set()

    assert await asyncio.to_thread(all_fetched.wait, 30)
    # Let the event loop run what the fetching thread scheduled
    await asyncio.sleep(0.1)
    queued = [downloader.queue.get_nowait() for _ in range(downloader.queue.qsize())]
    assert [ds for ds in queued if ds is not None] == []


@pytest.mark.asyncio
async def test_aborted_download_keeps_end_marker_when_all_images_were_fetched(
    mocker: MockerFixture,
):
    def fetch_study(patient_id, study_uid, callback):
        for i in range(1, 11):
            callback(_image(i))

    mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomServer")
    operator_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomOperator")
    operator_cls.return_value.fetch_study.side_effect = fetch_study

    downloader = DicomDownloader(server_id="1")
    stream = _start_download(downloader, mocker)
    await downloader.wait_until_ready()
    await anext(stream)
    # The fetching tasks have ended, so nobody else adds the marker again
    await asyncio.gather(*downloader._tasks)
    await stream.aclose()

    assert downloader.queue.get_nowait() is None


@pytest.mark.asyncio
async def test_download_aborted_before_the_fetch_starts_fetches_nothing(mocker: MockerFixture):
    aborted = threading.Event()
    ended = threading.Event()

    server_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomServer")
    operator_cls = mocker.patch("adit.selective_transfer.utils.dicom_downloader.DicomOperator")

    def get_server(**kwargs):
        aborted.wait(10)
        return mocker.MagicMock()

    server_cls.objects.accessible_by_user.return_value.get.side_effect = get_server
    downloader = DicomDownloader(server_id="1")
    fetch_put_study = downloader._fetch_put_study

    def fetch(*args, **kwargs):
        try:
            fetch_put_study(*args, **kwargs)
        finally:
            ended.set()

    mocker.patch.object(downloader, "_fetch_put_study", side_effect=fetch)
    _start_download(downloader, mocker)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(downloader.wait_until_ready(), 0.1)
    finally:
        aborted.set()

    assert await asyncio.to_thread(ended.wait, 5)
    operator_cls.assert_called_once()
    operator_cls.return_value.fetch_study.assert_not_called()
