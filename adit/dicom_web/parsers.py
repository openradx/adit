import io
from collections.abc import AsyncIterator

from django.http import HttpRequest
from pydicom import Dataset
from pydicom.errors import InvalidDicomError
from rest_framework.exceptions import NotAcceptable, ParseError

from adit.core.utils.dicom_utils import read_dataset


async def parse_request_in_chunks(
    request: HttpRequest, chunk_size: int = 1024 * 1024
) -> AsyncIterator[Dataset]:
    """Parse the DICOM parts of a multipart request one by one.

    Raises a ParseError if the body ends before the closing boundary. Such a body is
    incomplete (or completely empty), so treating it as a success would lose images silently.
    """
    try:
        media_type: str | None = request.content_type
        assert media_type is not None, "Content-Type header is required"
        boundary: bytes = media_type.split("boundary=")[1].strip('"').encode()
    except (IndexError, AssertionError):
        raise NotAcceptable("Invalid multipart request with no boundary")

    # The line break before a boundary belongs to the delimiter, not to the part. The first
    # boundary may be at the very start of the body, so we prepend a line break for it.
    delimiter = b"\r\n--" + boundary
    buffer = bytearray(b"\r\n")
    search_start = 0
    is_preamble = True  # Everything before the first boundary must be ignored

    while True:
        idx = buffer.find(delimiter, search_start)
        end = idx + len(delimiter)

        # The two bytes after the boundary are needed to detect the closing one.
        if idx == -1 or len(buffer) < end + 2:
            # Do not search the same bytes again when more data arrives, otherwise the
            # runtime is quadratic in the size of a part.
            search_start = idx if idx != -1 else max(0, len(buffer) - len(delimiter) + 1)
            chunk: bytes = request.read(chunk_size)
            if not chunk:
                raise ParseError(
                    "Incomplete multipart request: the body ended before the closing boundary."
                )
            buffer += chunk
            continue

        if not is_preamble:
            yield _get_dicom_from_part(bytes(buffer[:idx]))
        is_preamble = False

        if buffer[end : end + 2] == b"--":
            return

        del buffer[:end]
        search_start = 0


def _get_dicom_from_part(part: bytes) -> Dataset:
    """Read the dataset of a part, given as everything between two delimiters."""
    _, separator, content = part.partition(b"\r\n\r\n")
    if not separator:
        raise ParseError("Invalid part without header in multipart request.")

    try:
        return read_dataset(io.BytesIO(content))
    except InvalidDicomError:
        raise ParseError("Invalid DICOM data in multipart request.")
