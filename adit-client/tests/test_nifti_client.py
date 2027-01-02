from unittest.mock import MagicMock, patch

import pytest
from adit_client.client import AditClient
from dicomweb_client import DICOMwebClient
from pytest_mock import MockerFixture

NIFTI_METHODS = [
    ("retrieve_nifti_study", ("1.2",)),
    ("iter_nifti_study", ("1.2",)),
    ("retrieve_nifti_series", ("1.2", "1.2.3")),
    ("iter_nifti_series", ("1.2", "1.2.3")),
    ("retrieve_nifti_image", ("1.2", "1.2.3", "1.2.3.4")),
    ("iter_nifti_image", ("1.2", "1.2.3", "1.2.3.4")),
]


@pytest.mark.parametrize(("method", "uids"), NIFTI_METHODS)
@pytest.mark.parametrize(
    ("pseudonym", "params"), [("PSEUDO1", {"pseudonym": "PSEUDO1"}), (None, {})]
)
def test_sends_pseudonym(
    mocker: MockerFixture,
    method: str,
    uids: tuple[str, ...],
    pseudonym: str | None,
    params: dict[str, str],
):
    dicomweb_client = mocker.create_autospec(DICOMwebClient, instance=True)
    dicomweb_client._decode_multipart_message.return_value = []
    client = AditClient("http://localhost", "token")
    mocker.patch.object(client, "_create_dicom_web_client", return_value=dicomweb_client)

    # The iter_* methods are generators that only send the request once consumed.
    list(getattr(client, method)("ORTHANC1", *uids, pseudonym=pseudonym))

    dicomweb_client._http_get.assert_called_once()
    assert dicomweb_client._http_get.call_args.kwargs["params"] == params


@pytest.mark.parametrize("pseudonym", ["", "   "])
@pytest.mark.parametrize(("method", "uids"), NIFTI_METHODS)
def test_rejects_an_empty_pseudonym(
    mocker: MockerFixture, method: str, uids: tuple[str, ...], pseudonym: str
):
    dicomweb_client = mocker.create_autospec(DICOMwebClient, instance=True)
    client = AditClient("http://localhost", "token")
    mocker.patch.object(client, "_create_dicom_web_client", return_value=dicomweb_client)

    with pytest.raises(ValueError, match="pseudonym must not be empty"):
        list(getattr(client, method)("ORTHANC1", *uids, pseudonym=pseudonym))

    dicomweb_client._http_get.assert_not_called()


class TestExtractFilename:
    def test_valid_filename(self):
        client = AditClient("http://localhost", "token")
        result = client._extract_filename('attachment; filename="scan.nii.gz"')
        assert result == "scan.nii.gz"

    def test_filename_with_path(self):
        client = AditClient("http://localhost", "token")
        result = client._extract_filename('attachment; filename="path/to/scan.nii.gz"')
        assert result == "scan.nii.gz"

    def test_missing_header(self):
        client = AditClient("http://localhost", "token")
        with pytest.raises(ValueError, match="No filename found"):
            client._extract_filename(None)

    def test_no_filename_field(self):
        client = AditClient("http://localhost", "token")
        with pytest.raises(ValueError, match="No filename found"):
            client._extract_filename("attachment")


class TestExtractPartContentWithHeaders:
    def test_empty_bytes(self):
        client = AditClient("http://localhost", "token")
        assert client._extract_part_content_with_headers(b"") is None

    def test_boundary_marker(self):
        client = AditClient("http://localhost", "token")
        assert client._extract_part_content_with_headers(b"--") is None

    def test_crlf(self):
        client = AditClient("http://localhost", "token")
        assert client._extract_part_content_with_headers(b"\r\n") is None

    def test_boundary_with_crlf(self):
        client = AditClient("http://localhost", "token")
        assert client._extract_part_content_with_headers(b"--\r\n") is None

    def test_normal_content(self):
        client = AditClient("http://localhost", "token")
        part = b"Content-Type: application/octet-stream\r\n\r\ndata"
        assert client._extract_part_content_with_headers(part) == part


class TestIterMultipartResponse:
    def test_parses_parts_with_content_disposition(self):
        client = AditClient("http://localhost", "token")

        # Create a fake part with headers + content separated by \r\n\r\n
        part = (
            b"Content-Type: application/octet-stream\r\n"
            b'Content-Disposition: attachment; filename="scan.nii.gz"\r\n'
            b"\r\n"
            b"nifti content"
        )

        fake_dicomweb_client = MagicMock()
        fake_dicomweb_client._decode_multipart_message.return_value = [part]
        # Let _extract_part_content return part as-is (our patched method)
        fake_dicomweb_client._extract_part_content = client._extract_part_content_with_headers

        response = MagicMock()
        response.headers = {}

        with patch.object(client, "_create_dicom_web_client", return_value=fake_dicomweb_client):
            results = list(client._iter_multipart_response(response, stream=False))

        assert len(results) == 1
        assert results[0][0] == "scan.nii.gz"
        assert results[0][1].read() == b"nifti content"

    def test_falls_back_to_response_headers(self):
        client = AditClient("http://localhost", "token")

        # Part without Content-Disposition (no \r\n\r\n separator means no headers parsed)
        part = b"just raw content without headers"

        fake_dicomweb_client = MagicMock()
        fake_dicomweb_client._decode_multipart_message.return_value = [part]
        fake_dicomweb_client._extract_part_content = client._extract_part_content_with_headers

        fake_headers = MagicMock()
        fake_headers.items.return_value = [
            ("content-disposition", 'attachment; filename="fallback.nii.gz"')
        ]
        fake_headers.get.return_value = None

        response = MagicMock()
        response.headers = fake_headers

        with patch.object(client, "_create_dicom_web_client", return_value=fake_dicomweb_client):
            results = list(client._iter_multipart_response(response, stream=False))

        assert len(results) == 1
        assert results[0][0] == "fallback.nii.gz"

    def test_no_disposition_anywhere_raises(self):
        client = AditClient("http://localhost", "token")

        part = b"content without any disposition"

        fake_dicomweb_client = MagicMock()
        fake_dicomweb_client._decode_multipart_message.return_value = [part]
        fake_dicomweb_client._extract_part_content = client._extract_part_content_with_headers

        fake_headers = MagicMock()
        fake_headers.items.return_value = []
        fake_headers.get.return_value = None

        response = MagicMock()
        response.headers = fake_headers

        with patch.object(client, "_create_dicom_web_client", return_value=fake_dicomweb_client):
            with pytest.raises(ValueError, match="No Content-Disposition"):
                list(client._iter_multipart_response(response, stream=False))
