"""Unit tests for the STOW-RS multipart parser in ``adit.dicom_web.parsers``.

These tests exercise the pure (non-DB, non-network) request-parsing plumbing:
multipart boundary handling, error paths for malformed requests and the
chunk-spanning streaming behaviour. Datasets are built fully in-memory so the
tests do not depend on any sample files or a running PACS.
"""

import io
import time
from typing import cast

import pytest
from django.http import HttpRequest
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.uid import UID, ExplicitVRLittleEndian, generate_uid
from rest_framework.exceptions import NotAcceptable, ParseError

from adit.core.utils.dicom_utils import write_dataset
from adit.dicom_web.parsers import parse_request_in_chunks


def _make_dataset(sop_instance_uid: str = "1.2.3", patient_id: str = "P1") -> Dataset:
    """Build a minimal, writable DICOM dataset (with file meta)."""
    ds = Dataset()
    ds.PatientID = patient_id
    ds.PatientName = "Doe^John"
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.7"  # Secondary Capture
    ds.SOPInstanceUID = sop_instance_uid

    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = UID(ds.SOPClassUID)
    file_meta.MediaStorageSOPInstanceUID = UID(sop_instance_uid)
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta = file_meta
    ds.set_original_encoding(False, True)
    return ds


def _dicom_bytes(ds: Dataset) -> bytes:
    buffer = io.BytesIO()
    write_dataset(ds, buffer)
    return buffer.getvalue()


def _build_multipart_body(datasets: list[Dataset], boundary: str) -> bytes:
    """Assemble a ``multipart/related`` STOW-RS request body."""
    marker = b"--" + boundary.encode()
    body = b""
    for ds in datasets:
        body += marker + b"\r\n"
        body += b"Content-Type: application/dicom\r\n\r\n"
        body += _dicom_bytes(ds) + b"\r\n"
    body += marker + b"--\r\n"
    return body


class FakeRequest:
    """Minimal stand-in for an ``HttpRequest`` exposing ``content_type``/``read``."""

    def __init__(self, body: bytes, content_type: str | None) -> None:
        self._buffer = io.BytesIO(body)
        self.content_type = content_type

    def read(self, size: int) -> bytes:
        return self._buffer.read(size)


async def _collect(request: FakeRequest, **kwargs) -> list[Dataset]:
    results: list[Dataset] = []
    async for ds in parse_request_in_chunks(cast(HttpRequest, request), **kwargs):
        results.append(ds)
    return results


def _content_type(boundary: str, quoted: bool = False) -> str:
    value = f'"{boundary}"' if quoted else boundary
    return f"multipart/related; type=application/dicom; boundary={value}"


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parses_single_part():
    ds = _make_dataset("1.2.3")
    body = _build_multipart_body([ds], "myboundary")
    request = FakeRequest(body, _content_type("myboundary"))

    results = await _collect(request)

    assert len(results) == 1
    assert str(results[0].SOPInstanceUID) == "1.2.3"
    assert results[0].PatientID == "P1"


@pytest.mark.asyncio
async def test_parses_multiple_parts():
    """Several parts sharing a single chunk read must all be parsed.

    Regression guard for the bug where the parser split on only the first
    boundary per read, silently dropping the 2nd+ parts.
    """
    datasets = [_make_dataset(f"1.2.{i}") for i in range(3)]
    body = _build_multipart_body(datasets, "B")
    request = FakeRequest(body, _content_type("B"))

    results = await _collect(request)

    assert [str(ds.SOPInstanceUID) for ds in results] == ["1.2.0", "1.2.1", "1.2.2"]


@pytest.mark.asyncio
async def test_parses_multiple_parts_with_small_chunks():
    """With each part landing in its own chunk read, all parts are parsed.

    This is the same scenario as ``test_parses_multiple_parts`` but with a
    ``chunk_size`` small enough that no two boundaries share a single read,
    which avoids the single-boundary-per-chunk bug. It documents that the
    multipart assembly itself is correct; only the chunk-spanning split is not.
    """
    datasets = [_make_dataset(f"1.2.{i}") for i in range(3)]
    body = _build_multipart_body(datasets, "B")
    request = FakeRequest(body, _content_type("B"))

    results = await _collect(request, chunk_size=64)

    assert [str(ds.SOPInstanceUID) for ds in results] == ["1.2.0", "1.2.1", "1.2.2"]


@pytest.mark.asyncio
async def test_parses_quoted_boundary():
    ds = _make_dataset("9.9.9")
    body = _build_multipart_body([ds], "quoted-boundary")
    # boundary value wrapped in double quotes (the parser strips them).
    request = FakeRequest(body, _content_type("quoted-boundary", quoted=True))

    results = await _collect(request)

    assert len(results) == 1
    assert str(results[0].SOPInstanceUID) == "9.9.9"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        'multipart/related; boundary=B; type="application/dicom"',
        'multipart/related; boundary="B"; type="application/dicom"',
        'multipart/related; type="application/dicom"; Boundary=B ; start=x',
    ],
)
async def test_parses_boundary_followed_by_other_parameters(content_type: str):
    datasets = [_make_dataset(f"1.2.{i}") for i in range(3)]
    request = FakeRequest(_build_multipart_body(datasets, "B"), content_type)

    results = await _collect(request)

    assert [str(ds.SOPInstanceUID) for ds in results] == ["1.2.0", "1.2.1", "1.2.2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 7, 1024 * 1024])
@pytest.mark.parametrize(
    "lookalike", [b"\r\n--B--X", b"\r\n--BXY", b"\r\n--B-", b"\r\n--B \rX", b"\r\n--B\r\r\n--BB"]
)
async def test_keeps_image_data_that_looks_like_a_delimiter(lookalike: bytes, chunk_size: int):
    datasets = [_make_dataset(f"1.2.{i}") for i in range(3)]
    datasets[0].EncapsulatedDocument = b"A" * 50 + lookalike + b"A" * (50 - len(lookalike) % 2)
    request = FakeRequest(_build_multipart_body(datasets, "B"), 'multipart/related; boundary="B"')

    results = await _collect(request, chunk_size=chunk_size)

    assert [str(ds.SOPInstanceUID) for ds in results] == ["1.2.0", "1.2.1", "1.2.2"]
    assert results[0].EncapsulatedDocument.count(lookalike) == 1
    assert len(results[0].EncapsulatedDocument) >= 100


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 1024 * 1024])
@pytest.mark.parametrize("epilogue", [b"", b" \t", b"\r\n", b" \r\nepilogue"])
async def test_accepts_padding_and_epilogue(epilogue: bytes, chunk_size: int):
    datasets = [_make_dataset(f"1.2.{i}") for i in range(2)]
    body = _build_multipart_body(datasets, "B").rstrip(b"\r\n")
    assert body.endswith(b"--B--")
    body = body.replace(b"--B\r\n", b"--B \t\r\n") + epilogue
    request = FakeRequest(body, "multipart/related; boundary=B")

    results = await _collect(request, chunk_size=chunk_size)

    assert [str(ds.SOPInstanceUID) for ds in results] == ["1.2.0", "1.2.1"]


@pytest.mark.asyncio
async def test_streaming_across_small_chunks():
    """A boundary split across several ``read`` calls must still be detected."""
    ds = _make_dataset("4.5.6")
    body = _build_multipart_body([ds], "B")
    request = FakeRequest(body, _content_type("B"))

    # chunk_size of 7 forces the boundary to span multiple reads.
    results = await _collect(request, chunk_size=7)

    assert len(results) == 1
    assert str(results[0].SOPInstanceUID) == "4.5.6"


@pytest.mark.asyncio
async def test_empty_multipart_body_yields_nothing():
    """A body with only the closing boundary yields no datasets (no crash)."""
    body = b"--B--\r\n"
    request = FakeRequest(body, _content_type("B"))

    results = await _collect(request)

    assert results == []


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_boundary_raises_not_acceptable():
    request = FakeRequest(b"whatever", "multipart/related")

    with pytest.raises(NotAcceptable):
        await _collect(request)


@pytest.mark.asyncio
async def test_missing_content_type_raises_not_acceptable():
    # content_type is None -> the assert is caught and re-raised as NotAcceptable.
    request = FakeRequest(b"whatever", None)

    with pytest.raises(NotAcceptable):
        await _collect(request)


@pytest.mark.asyncio
async def test_content_type_without_boundary_keyword_raises_not_acceptable():
    request = FakeRequest(b"data", "application/dicom")

    with pytest.raises(NotAcceptable):
        await _collect(request)


@pytest.mark.asyncio
async def test_part_without_header_raises_parse_error():
    request = FakeRequest(b"--B\r\nno header\r\n--B--\r\n", _content_type("B"))

    with pytest.raises(ParseError, match="without header"):
        await _collect(request)


# ---------------------------------------------------------------------------
# No silent data loss
# ---------------------------------------------------------------------------


def _make_image(pixel_data: bytes, sop_instance_uid: str = "1.2.3") -> Dataset:
    ds = _make_dataset(sop_instance_uid)
    ds.Rows = 1
    ds.Columns = 1
    ds.BitsAllocated = 8
    ds.BitsStored = 8
    ds.HighBit = 7
    ds.PixelRepresentation = 0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.PixelData = pixel_data
    return ds


@pytest.mark.asyncio
async def test_empty_body_raises_parse_error():
    """A client that retries with an exhausted generator sends an empty body.

    This must not look like a successful upload of zero images.
    """
    with pytest.raises(ParseError, match="Incomplete"):
        await _collect(FakeRequest(b"", _content_type("B")))


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [4, 5, 100, 1000])
async def test_truncated_body_raises_parse_error(missing: int):
    """The complete parts are parsed, but the truncated one is never returned."""
    datasets = [_make_image(b"\x01" * 2000, f"1.2.{i}") for i in range(2)]
    # Without the last 4 bytes ("--" and the line break) the last boundary is no closing one.
    body = _build_multipart_body(datasets, "B")[:-missing]

    results: list[Dataset] = []
    with pytest.raises(ParseError, match="Incomplete"):
        request = cast(HttpRequest, FakeRequest(body, _content_type("B")))
        async for ds in parse_request_in_chunks(request, chunk_size=64):
            results.append(ds)

    assert [str(ds.SOPInstanceUID) for ds in results] == ["1.2.0"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tail", [b"  ", b"\r\n", b"\r\n\n ", b"\t\x0b"])
async def test_keeps_trailing_whitespace_bytes_of_pixel_data(tail: bytes):
    pixel_data = b"\x01" * 100 + tail
    body = _build_multipart_body([_make_image(pixel_data)], "B")

    results = await _collect(FakeRequest(body, _content_type("B")))

    assert [ds.PixelData for ds in results] == [pixel_data]


@pytest.mark.asyncio
async def test_boundary_inside_of_binary_data_is_no_delimiter():
    """Only a boundary at the start of a line separates parts."""
    pixel_data = b"\x01\x01--B\x01\x01\x01"
    body = _build_multipart_body([_make_image(pixel_data)], "B")

    results = await _collect(FakeRequest(body, _content_type("B")))

    assert [ds.PixelData for ds in results] == [pixel_data]


@pytest.mark.asyncio
async def test_runtime_is_linear_in_part_size():
    """Searching the whole buffer again for every chunk takes minutes here."""
    pixel_data = b"\x01" * (32 * 1024 * 1024)
    body = _build_multipart_body([_make_image(pixel_data)], "B" * 36)

    start = time.monotonic()
    results = await _collect(FakeRequest(body, _content_type("B" * 36)), chunk_size=512)

    assert len(results) == 1
    assert time.monotonic() - start < 10


@pytest.mark.asyncio
async def test_runtime_is_linear_in_padding_like_image_data():
    """Scanning all the spaces after a boundary again for every chunk takes minutes here."""
    pixel_data = b"\r\n--B" + b" " * (8 * 1024 * 1024) + b"X"
    body = _build_multipart_body([_make_image(pixel_data)], "B")

    start = time.monotonic()
    results = await _collect(FakeRequest(body, _content_type("B")), chunk_size=512)

    assert [ds.PixelData for ds in results] == [pixel_data]
    assert time.monotonic() - start < 10
