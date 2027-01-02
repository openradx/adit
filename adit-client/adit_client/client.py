import importlib.metadata
import os
import time
from collections.abc import Iterator
from io import BytesIO

import requests
from dicomweb_client import DICOMwebClient, session_utils
from pydicom import Dataset
from urllib3.exceptions import ReadTimeoutError

# (connect, read) timeout in seconds of an upload. The server only responds after it has
# forwarded all images to the PACS, which can take long.
STORE_TIMEOUT = (20, 600)
STORE_MAX_ATTEMPTS = 5
STORE_RETRIABLE_STATUS_CODES = (408, 429, 503, 504)


class AditClient:
    def __init__(
        self,
        server_url: str,
        auth_token: str,
        verify: str | bool = True,
        trial_protocol_id: str | None = None,
        trial_protocol_name: str | None = None,
        timeout: float | tuple[float | None, float | None] = (20, None),
    ) -> None:
        """Create a client for the DICOMweb API of an ADIT server.

        timeout is passed to requests: seconds, or a (connect, read) tuple in which None
        waits forever. ADIT only answers once the first image arrived from the PACS (the
        metadata methods once all arrived, the NIfTI methods once the first series is
        converted), so the read timeout is off by default. Uploads use STORE_TIMEOUT instead.
        """
        self.server_url = server_url
        self.auth_token = auth_token
        self.verify = verify
        self.trial_protocol_id = trial_protocol_id
        self.trial_protocol_name = trial_protocol_name
        self.timeout = timeout
        self.__version__ = importlib.metadata.version("adit-client")

    def search_for_studies(
        self, ae_title: str, query: dict[str, str] | None = None
    ) -> list[Dataset]:
        """Search for studies."""
        results = self._create_dicom_web_client(ae_title).search_for_studies(search_filters=query)
        return [Dataset.from_json(result) for result in results]

    def search_for_series(
        self, ae_title: str, study_uid: str, query: dict[str, str] | None = None
    ) -> list[Dataset]:
        """Search for series."""
        results = self._create_dicom_web_client(ae_title).search_for_series(
            study_uid, search_filters=query
        )
        return [Dataset.from_json(result) for result in results]

    def search_for_images(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        query: dict[str, str] | None = None,
    ) -> list[Dataset]:
        """Search for images."""
        results = self._create_dicom_web_client(ae_title).search_for_instances(
            study_uid, series_uid, search_filters=query
        )
        return [Dataset.from_json(result) for result in results]

    def retrieve_study(
        self, ae_title: str, study_uid: str, pseudonym: str | None = None
    ) -> list[Dataset]:
        """Retrieve all instances of a study."""
        return self._create_dicom_web_client(ae_title).retrieve_study(
            study_uid,
            additional_params=self._retrieve_params(pseudonym),
        )

    def retrieve_study_metadata(
        self, ae_title: str, study_uid: str, pseudonym: str | None = None
    ) -> list[dict[str, dict]]:
        """Retrieve the metadata for all instances of a study."""
        return self._create_dicom_web_client(ae_title).retrieve_study_metadata(
            study_uid, additional_params=self._retrieve_params(pseudonym)
        )

    def iter_study(
        self, ae_title: str, study_uid: str, pseudonym: str | None = None
    ) -> Iterator[Dataset]:
        """Iterate over all instances of a study."""
        yield from self._create_dicom_web_client(ae_title).iter_study(
            study_uid, additional_params=self._retrieve_params(pseudonym)
        )

    def retrieve_series(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        pseudonym: str | None = None,
    ) -> list[Dataset]:
        """Retrieve all instances of a series."""
        return self._create_dicom_web_client(ae_title).retrieve_series(
            study_uid,
            series_instance_uid=series_uid,
            additional_params=self._retrieve_params(pseudonym),
        )

    def retrieve_series_metadata(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        pseudonym: str | None = None,
    ) -> list[dict[str, dict]]:
        """Retrieve the metadata for all instances of a series."""
        return self._create_dicom_web_client(ae_title).retrieve_series_metadata(
            study_uid,
            series_instance_uid=series_uid,
            additional_params=self._retrieve_params(pseudonym),
        )

    def iter_series(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        pseudonym: str | None = None,
    ) -> Iterator[Dataset]:
        """Iterate over all instances of a series."""
        yield from self._create_dicom_web_client(ae_title).iter_series(
            study_uid,
            series_instance_uid=series_uid,
            additional_params=self._retrieve_params(pseudonym),
        )

    def retrieve_image(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        image_uid: str,
        pseudonym: str | None = None,
    ) -> Dataset:
        """Retrieve an image."""
        return self._create_dicom_web_client(ae_title).retrieve_instance(
            study_uid, series_uid, image_uid, additional_params=self._retrieve_params(pseudonym)
        )

    def retrieve_image_metadata(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        image_uid: str,
        pseudonym: str | None = None,
    ) -> dict[str, dict]:
        """Retrieve the metadata for an image."""
        return self._create_dicom_web_client(ae_title).retrieve_instance_metadata(
            study_uid, series_uid, image_uid, additional_params=self._retrieve_params(pseudonym)
        )

    def store_images(self, ae_title: str, images: list[Dataset]) -> Dataset:
        """Store images."""
        images = list(images)  # An iterator would be exhausted when we retry
        dicomweb_client = self._create_dicom_web_client(ae_title, timeout=STORE_TIMEOUT)

        # DICOMwebClient sends larger uploads with a generator that is already exhausted when
        # it retries the request, so that it would send an empty body. We must therefore retry
        # on our own. A read timeout is not retried as the server may still be busy storing.
        dicomweb_client.set_http_retry_params(retry=False)
        for attempt in range(1, STORE_MAX_ATTEMPTS):
            try:
                return dicomweb_client.store_instances(images)
            except requests.HTTPError as err:
                assert err.response is not None
                if err.response.status_code not in STORE_RETRIABLE_STATUS_CODES:
                    raise
            except requests.exceptions.SSLError:
                raise  # An invalid certificate is a permanent error, but also a ConnectionError
            except requests.ConnectionError as err:
                # Requests raises a read timeout in the middle of the response as ConnectionError
                if err.args and isinstance(err.args[0], ReadTimeoutError):
                    raise
            time.sleep(2**attempt)
        return dicomweb_client.store_instances(images)

    def retrieve_nifti_study(
        self, ae_title: str, study_uid: str, pseudonym: str | None = None
    ) -> list[tuple[str, BytesIO]]:
        """Retrieve NIfTI files for a study."""
        url = f"{self.server_url}/api/dicom-web/{ae_title}/wadors/studies/{study_uid}/nifti"
        dicomweb_client = self._create_dicom_web_client(ae_title)
        response = dicomweb_client._http_get(
            url,
            params=self._retrieve_params(pseudonym),
            headers={"Accept": "multipart/related; type=application/octet-stream"},
            stream=True,
        )
        response.raise_for_status()
        return list(self._iter_multipart_response(response, stream=False))

    def iter_nifti_study(
        self, ae_title: str, study_uid: str, pseudonym: str | None = None
    ) -> Iterator[tuple[str, BytesIO]]:
        """Iterate over NIfTI files for a study."""
        url = f"{self.server_url}/api/dicom-web/{ae_title}/wadors/studies/{study_uid}/nifti"
        dicomweb_client = self._create_dicom_web_client(ae_title)
        response = dicomweb_client._http_get(
            url,
            params=self._retrieve_params(pseudonym),
            headers={"Accept": "multipart/related; type=application/octet-stream"},
            stream=True,
        )
        response.raise_for_status()
        yield from self._iter_multipart_response(response, stream=True)

    def retrieve_nifti_series(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        pseudonym: str | None = None,
    ) -> list[tuple[str, BytesIO]]:
        """Retrieve NIfTI files for a series."""
        url = (
            f"{self.server_url}/api/dicom-web/{ae_title}/wadors/studies/{study_uid}/"
            f"series/{series_uid}/nifti"
        )
        dicomweb_client = self._create_dicom_web_client(ae_title)
        response = dicomweb_client._http_get(
            url,
            params=self._retrieve_params(pseudonym),
            headers={"Accept": "multipart/related; type=application/octet-stream"},
            stream=True,
        )
        response.raise_for_status()
        return list(self._iter_multipart_response(response, stream=False))

    def iter_nifti_series(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        pseudonym: str | None = None,
    ) -> Iterator[tuple[str, BytesIO]]:
        """Iterate over NIfTI files for a series."""
        url = (
            f"{self.server_url}/api/dicom-web/{ae_title}/wadors/studies/{study_uid}/"
            f"series/{series_uid}/nifti"
        )
        dicomweb_client = self._create_dicom_web_client(ae_title)
        response = dicomweb_client._http_get(
            url,
            params=self._retrieve_params(pseudonym),
            headers={"Accept": "multipart/related; type=application/octet-stream"},
            stream=True,
        )
        response.raise_for_status()
        yield from self._iter_multipart_response(response, stream=True)

    def retrieve_nifti_image(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        image_uid: str,
        pseudonym: str | None = None,
    ) -> list[tuple[str, BytesIO]]:
        """Retrieve NIfTI files for a single image."""
        url = (
            f"{self.server_url}/api/dicom-web/{ae_title}/wadors/studies/{study_uid}/"
            f"series/{series_uid}/instances/{image_uid}/nifti"
        )
        dicomweb_client = self._create_dicom_web_client(ae_title)
        response = dicomweb_client._http_get(
            url,
            params=self._retrieve_params(pseudonym),
            headers={"Accept": "multipart/related; type=application/octet-stream"},
            stream=True,
        )
        response.raise_for_status()
        return list(self._iter_multipart_response(response, stream=False))

    def iter_nifti_image(
        self,
        ae_title: str,
        study_uid: str,
        series_uid: str,
        image_uid: str,
        pseudonym: str | None = None,
    ) -> Iterator[tuple[str, BytesIO]]:
        """Iterate over NIfTI files for a single image."""
        url = (
            f"{self.server_url}/api/dicom-web/{ae_title}/wadors/studies/{study_uid}/"
            f"series/{series_uid}/instances/{image_uid}/nifti"
        )
        dicomweb_client = self._create_dicom_web_client(ae_title)
        response = dicomweb_client._http_get(
            url,
            params=self._retrieve_params(pseudonym),
            headers={"Accept": "multipart/related; type=application/octet-stream"},
            stream=True,
        )
        response.raise_for_status()
        yield from self._iter_multipart_response(response, stream=True)

    def _extract_filename(self, content_disposition: str | None) -> str:
        """Extract filename from Content-Disposition header."""
        if not content_disposition or "filename=" not in content_disposition:
            raise ValueError("No filename found in Content-Disposition header")
        filename = content_disposition.split("filename=")[1].strip('"')
        filename = os.path.basename(filename)
        if not filename:
            raise ValueError("Content-Disposition filename resolved to empty string")
        return filename

    def _extract_part_content_with_headers(self, part: bytes) -> bytes | None:
        """Extract content from a multipart part, keeping headers intact.

        Used to patch DICOMwebClient's _extract_part_content to allow access
        to per-part headers (especially Content-Disposition for filenames).
        """
        if part in (b"", b"--", b"\r\n") or part.startswith(b"--\r\n"):
            return None
        return part

    # NOTE: This method monkey-patches DICOMwebClient._extract_part_content and
    # uses DICOMwebClient._decode_multipart_message — both private APIs.
    # These methods are not part of the public interface and may change without
    # warning. If dicomweb-client is upgraded, verify that these private methods
    # still exist and behave the same way.
    def _iter_multipart_response(self, response, stream=False) -> Iterator[tuple[str, BytesIO]]:
        """Parse a multipart response, yielding (filename, content) tuples."""
        dicomweb_client = self._create_dicom_web_client("")
        original_extract_method = dicomweb_client._extract_part_content

        try:
            dicomweb_client._extract_part_content = self._extract_part_content_with_headers

            for part in dicomweb_client._decode_multipart_message(response, stream=stream):
                headers = {}
                content = part

                idx = part.find(b"\r\n\r\n")
                if idx > -1:
                    headers_bytes = part[:idx]
                    content = part[idx + 4 :]

                    for header_line in headers_bytes.split(b"\r\n"):
                        if header_line and b":" in header_line:
                            name, value = header_line.split(b":", 1)
                            headers[name.decode("utf-8").strip()] = value.decode("utf-8").strip()

                content_disposition = headers.get("Content-Disposition")
                if content_disposition:
                    filename = self._extract_filename(content_disposition)
                else:
                    for header, value in response.headers.items():
                        if header.lower() == "content-disposition":
                            filename = self._extract_filename(value)
                            break
                    else:
                        raise ValueError("No Content-Disposition header found in response")

                yield (filename, BytesIO(content))
        finally:
            dicomweb_client._extract_part_content = original_extract_method

    def _retrieve_params(self, pseudonym: str | None) -> dict[str, str]:
        """Query parameters that make the server pseudonymize and set the trial protocol."""
        # An empty pseudonym would silently return the original, identifiable data
        if pseudonym is not None and not pseudonym.strip():
            raise ValueError("The pseudonym must not be empty, pass None to not pseudonymize.")

        params = {}
        if pseudonym:
            params["pseudonym"] = pseudonym
        if self.trial_protocol_id:
            params["trial_protocol_id"] = self.trial_protocol_id
        if self.trial_protocol_name:
            params["trial_protocol_name"] = self.trial_protocol_name
        return params

    def _create_dicom_web_client(
        self, ae_title: str, timeout: tuple[float, float] | None = None
    ) -> DICOMwebClient:
        session = session_utils.create_session()

        if isinstance(self.verify, bool):
            session.verify = self.verify
        else:
            session = session_utils.add_certs_to_session(session=session, ca_bundle=self.verify)

        return DICOMwebClient(
            session=session,
            url=f"{self.server_url}/api/dicom-web/{ae_title}",
            qido_url_prefix="qidors",
            wado_url_prefix="wadors",
            stow_url_prefix="stowrs",
            headers={
                "Authorization": f"Token {self.auth_token}",
                "User-Agent": f"python-adit_client/{self.__version__}",
            },
            timeout=timeout or self.timeout,
        )
