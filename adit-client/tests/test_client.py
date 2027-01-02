import pytest
import requests
from adit_client.client import STORE_TIMEOUT, AditClient
from adit_client.utils.testing_helpers import create_admin_with_group_and_token
from dicomweb_client import DICOMwebClient
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
from pytest_django.live_server_helper import LiveServer
from pytest_mock import MockerFixture
from urllib3 import HTTPConnectionPool
from urllib3.exceptions import ReadTimeoutError

from adit.core.models import DicomServer


@pytest.mark.django_db
def test_store_study(live_server: LiveServer, mocker: MockerFixture):
    mocker.patch("adit.dicom_web.views.stow_store", return_value=DicomServer(name="ORTHANC1"))
    mocker.patch("adit.dicom_web.views.WebDicomAPIView._get_dicom_server", return_value=[])

    _, _, token = create_admin_with_group_and_token()
    client = AditClient(live_server.url, token)

    result = client.store_images("ORTHANC1", [])
    assert len(result.FailedSOPSequence) == 0


def _make_large_image() -> Dataset:
    """An image that is larger than the chunk size of DICOMwebClient (1 MB)."""
    ds = Dataset()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.7"
    ds.SOPInstanceUID = generate_uid()
    ds.EncapsulatedDocument = b"x" * 2_000_000
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    return ds


def _make_response(status_code: int, content: bytes = b"") -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response.headers["Content-Type"] = "application/dicom+json"
    return response


def _mock_post(mocker: MockerFixture, outcomes: list[requests.Response | Exception]) -> list[bytes]:
    """Let the POST requests end with the given outcomes and return the bodies they sent."""
    bodies: list[bytes] = []

    def post(url, data, timeout, **kwargs):
        assert timeout == STORE_TIMEOUT
        bodies.append(b"".join(data))
        outcome = outcomes[len(bodies) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    mocker.patch("requests.Session.post", side_effect=post)
    mocker.patch("time.sleep")
    return bodies


@pytest.mark.parametrize("failure", [_make_response(503), requests.ConnectionError()])
def test_store_images_sends_all_images_again_on_retry(mocker: MockerFixture, failure):
    success = _make_response(200, b'{"00081198": {"vr": "SQ", "Value": []}}')
    bodies = _mock_post(mocker, [failure, failure, success])

    result = AditClient("http://localhost", "token").store_images(
        "ORTHANC1", [_make_large_image(), _make_large_image()]
    )

    assert len(result.FailedSOPSequence) == 0
    assert len(bodies) == 3
    assert len(bodies[0]) > 4_000_000
    assert bodies[0] == bodies[1] == bodies[2]


def test_store_images_ignores_the_timeout_of_the_client(mocker: MockerFixture):
    success = _make_response(200, b'{"00081198": {"vr": "SQ", "Value": []}}')
    bodies = _mock_post(mocker, [success])  # Asserts STORE_TIMEOUT

    client = AditClient("http://localhost", "token", timeout=5)
    client.store_images("ORTHANC1", [_make_large_image()])

    assert len(bodies) == 1


def test_store_images_accepts_iterator_on_retry(mocker: MockerFixture):
    success = _make_response(200, b'{"00081198": {"vr": "SQ", "Value": []}}')
    bodies = _mock_post(mocker, [_make_response(503), success])

    images = iter([_make_large_image()])
    AditClient("http://localhost", "token").store_images("ORTHANC1", images)  # type: ignore

    assert len(bodies[0]) > 2_000_000
    assert bodies[0] == bodies[1]


@pytest.mark.parametrize(
    ("failure", "error", "attempts"),
    [
        (_make_response(503), requests.HTTPError, 5),
        (_make_response(400), requests.HTTPError, 1),
        (requests.ReadTimeout(), requests.ReadTimeout, 1),
        (requests.exceptions.SSLError(), requests.exceptions.SSLError, 1),
        (
            requests.ConnectionError(ReadTimeoutError(HTTPConnectionPool("x"), "/", "Timeout")),
            requests.ConnectionError,
            1,
        ),
    ],
)
def test_store_images_raises_when_upload_fails(
    mocker: MockerFixture, failure, error: type[Exception], attempts: int
):
    bodies = _mock_post(mocker, [failure] * 5)

    with pytest.raises(error):
        AditClient("http://localhost", "token").store_images("ORTHANC1", [_make_large_image()])

    assert len(bodies) == attempts


# Each retrieve method of AditClient, the DICOMwebClient method it calls and its UIDs
RETRIEVE_METHODS = [
    ("retrieve_study", "retrieve_study", ("1.2",)),
    ("retrieve_study_metadata", "retrieve_study_metadata", ("1.2",)),
    ("iter_study", "iter_study", ("1.2",)),
    ("retrieve_series", "retrieve_series", ("1.2", "1.2.3")),
    ("retrieve_series_metadata", "retrieve_series_metadata", ("1.2", "1.2.3")),
    ("iter_series", "iter_series", ("1.2", "1.2.3")),
    ("retrieve_image", "retrieve_instance", ("1.2", "1.2.3", "1.2.3.4")),
    ("retrieve_image_metadata", "retrieve_instance_metadata", ("1.2", "1.2.3", "1.2.3.4")),
]


@pytest.mark.parametrize(("method", "dicomweb_method", "uids"), RETRIEVE_METHODS)
def test_retrieve_sends_pseudonym_and_trial_protocol(
    mocker: MockerFixture, method: str, dicomweb_method: str, uids: tuple[str, ...]
):
    dicomweb_client = mocker.create_autospec(DICOMwebClient, instance=True)
    getattr(dicomweb_client, dicomweb_method).return_value = []
    client = AditClient(
        "http://localhost", "token", trial_protocol_id="TRIAL1", trial_protocol_name="Trial One"
    )
    mocker.patch.object(client, "_create_dicom_web_client", return_value=dicomweb_client)

    # The iter_* methods are generators that only send the request once consumed.
    list(getattr(client, method)("ORTHANC1", *uids, pseudonym="PSEUDO1"))

    assert getattr(dicomweb_client, dicomweb_method).call_args.kwargs["additional_params"] == {
        "pseudonym": "PSEUDO1",
        "trial_protocol_id": "TRIAL1",
        "trial_protocol_name": "Trial One",
    }


@pytest.mark.parametrize(("method", "dicomweb_method", "uids"), RETRIEVE_METHODS)
def test_retrieve_sends_no_params_when_none_given(
    mocker: MockerFixture, method: str, dicomweb_method: str, uids: tuple[str, ...]
):
    dicomweb_client = mocker.create_autospec(DICOMwebClient, instance=True)
    getattr(dicomweb_client, dicomweb_method).return_value = []
    client = AditClient("http://localhost", "token")
    mocker.patch.object(client, "_create_dicom_web_client", return_value=dicomweb_client)

    list(getattr(client, method)("ORTHANC1", *uids))

    getattr(dicomweb_client, dicomweb_method).assert_called_once()
    call = getattr(dicomweb_client, dicomweb_method).call_args
    assert call.kwargs["additional_params"] == {}
    # The series methods pass the series UID by keyword
    sent_uids = list(call.args)
    if "series_instance_uid" in call.kwargs:
        sent_uids.append(call.kwargs["series_instance_uid"])
    assert tuple(sent_uids) == uids


@pytest.mark.parametrize("pseudonym", ["", "   "])
@pytest.mark.parametrize(("method", "dicomweb_method", "uids"), RETRIEVE_METHODS)
def test_retrieve_rejects_an_empty_pseudonym(
    mocker: MockerFixture, method: str, dicomweb_method: str, uids: tuple[str, ...], pseudonym: str
):
    dicomweb_client = mocker.create_autospec(DICOMwebClient, instance=True)
    client = AditClient("http://localhost", "token")
    mocker.patch.object(client, "_create_dicom_web_client", return_value=dicomweb_client)

    with pytest.raises(ValueError, match="pseudonym must not be empty"):
        list(getattr(client, method)("ORTHANC1", *uids, pseudonym=pseudonym))

    getattr(dicomweb_client, dicomweb_method).assert_not_called()


@pytest.mark.parametrize(
    ("kwargs", "timeout"),
    [({}, (20, None)), ({"timeout": 30}, 30), ({"timeout": (None, None)}, (None, None))],
)
def test_dicomweb_client_gets_the_timeout(mocker: MockerFixture, kwargs: dict, timeout):
    # dicomweb-client defaults to 20 s for every read, while ADIT only answers once the
    # first image arrived from the PACS.
    dicomweb_client_class = mocker.patch("adit_client.client.DICOMwebClient", autospec=True)
    client = AditClient("http://localhost", "token", **kwargs)

    client._create_dicom_web_client("ORTHANC1")

    assert dicomweb_client_class.call_args.kwargs["timeout"] == timeout
