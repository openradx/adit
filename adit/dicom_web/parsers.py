import io
import re
from collections.abc import AsyncIterator

from django.http import HttpRequest
from django.utils.http import parse_header_parameters
from pydicom import Dataset
from pydicom.errors import InvalidDicomError
from rest_framework.exceptions import NotAcceptable, ParseError

from adit.core.utils.dicom_utils import read_dataset

# What may follow the boundary in a delimiter line: the marker of the closing boundary and padding.
# The padding is limited as it is scanned again whenever more data arrives.
DELIMITER_SUFFIX = re.compile(rb"(--)?[ \t]{0,256}")


async def parse_request_in_chunks(
    request: HttpRequest, chunk_size: int = 1024 * 1024
) -> AsyncIterator[Dataset]:
    """Parse the DICOM parts of a multipart request one by one.

    Raises a ParseError if the body ends before the closing boundary. Such a body is
    incomplete (or completely empty), so treating it as a success would lose images silently.
    """
    _, params = parse_header_parameters(request.content_type or "")
    boundary = params.get("boundary", "").encode()
    if not boundary:
        raise NotAcceptable("Invalid multipart request with no boundary")

    # The line break before a boundary belongs to the delimiter, not to the part. The first
    # boundary may be at the very start of the body, so we prepend a line break for it.
    delimiter = b"\r\n--" + boundary
    buffer = bytearray(b"\r\n")
    search_start = 0
    is_preamble = True  # Everything before the first boundary must be ignored

    while True:
        idx = buffer.find(delimiter, search_start)
        is_closing = False
        suffix_end = len(buffer)

        if idx != -1:
            suffix = DELIMITER_SUFFIX.match(buffer, idx + len(delimiter))
            assert suffix is not None  # The pattern also matches an empty suffix
            is_closing = suffix[1] is not None
            suffix_end = suffix.end()

        line_end = bytes(buffer[suffix_end : suffix_end + 2])
        if line_end in (b"", b"\r", b"-"):  # We need more data to find or check the delimiter
            chunk: bytes = request.read(chunk_size)
            if chunk:
                # Do not search the same bytes again, otherwise the runtime is quadratic in the
                # size of a part.
                search_start = idx if idx != -1 else max(0, len(buffer) - len(delimiter) + 1)
                buffer += chunk
                continue

            # The line break after the closing boundary is optional at the end of the body.
            if not is_closing or line_end:
                raise ParseError(
                    "Incomplete multipart request: the body ended before the closing boundary."
                )
        elif line_end != b"\r\n":
            # The image itself contains these bytes, as a delimiter must fill the whole line.
            search_start = idx + 1
            continue

        if not is_preamble:
            yield _get_dicom_from_part(bytes(buffer[:idx]))
        is_preamble = False

        if is_closing:
            return

        del buffer[:suffix_end]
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
