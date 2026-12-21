import asyncio
import threading
from collections.abc import Iterator
from typing import Literal, cast

import pytest
from pydicom import Dataset

from adit.core.errors import DicomError, RetriableDicomError
from adit.core.models import DicomServer
from adit.core.utils.dicom_dataset import QueryDataset, ResultDataset
from adit.dicom_web.errors import BadGatewayApiError, ServiceUnavailableApiError
from adit.dicom_web.utils import qidors_utils

Level = Literal["STUDY", "SERIES", "IMAGE"]

LEVELS: list[Level] = ["STUDY", "SERIES", "IMAGE"]


class FakeOperator:
    """Its find methods are generators, like those of the real operator."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, QueryDataset, int | None]] = []

    def query(self) -> Iterator[ResultDataset]:
        yield ResultDataset(Dataset())

    def find_studies(self, query: QueryDataset, limit_results: int | None = None):
        self.calls.append(("STUDY", query, limit_results))
        yield from self.query()

    def find_series(self, query: QueryDataset, limit_results: int | None = None):
        self.calls.append(("SERIES", query, limit_results))
        yield from self.query()

    def find_images(self, query: QueryDataset, limit_results: int | None = None):
        self.calls.append(("IMAGE", query, limit_results))
        yield from self.query()


def use_operator(monkeypatch: pytest.MonkeyPatch, operator: FakeOperator) -> None:
    monkeypatch.setattr(qidors_utils, "DicomOperator", lambda server: operator)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
async def test_qido_find_keeps_event_loop_free(monkeypatch: pytest.MonkeyPatch, level: Level):
    loop_ran = threading.Event()
    loop_ran_during_query: list[bool] = []

    class WaitingOperator(FakeOperator):
        def query(self) -> Iterator[ResultDataset]:
            # Only the event loop sets it, so this times out if the query blocks the loop
            loop.call_soon_threadsafe(loop_ran.set)
            loop_ran_during_query.append(loop_ran.wait(timeout=2))
            yield from super().query()

    loop = asyncio.get_running_loop()
    use_operator(monkeypatch, WaitingOperator())

    results = await qidors_utils.qido_find(
        cast(DicomServer, None), QueryDataset.create(), None, level
    )

    assert len(results) == 1
    assert loop_ran_during_query == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
async def test_qido_find_passes_query_and_returns_results(
    monkeypatch: pytest.MonkeyPatch, level: Level
):
    expected = [ResultDataset(Dataset()), ResultDataset(Dataset())]

    class ResultsOperator(FakeOperator):
        def query(self) -> Iterator[ResultDataset]:
            yield from expected

    operator = ResultsOperator()
    use_operator(monkeypatch, operator)
    query = QueryDataset.create()

    results = await qidors_utils.qido_find(cast(DicomServer, None), query, 7, level)

    assert results == expected
    assert operator.calls == [(level, query, 7)]


@pytest.mark.asyncio
@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize(
    ("error", "api_error"),
    [
        (RetriableDicomError, ServiceUnavailableApiError),
        (DicomError, BadGatewayApiError),
        (ValueError, ValueError),  # The views turn it into a 400 response
    ],
)
async def test_qido_find_maps_errors_raised_while_querying(
    monkeypatch: pytest.MonkeyPatch,
    level: Level,
    error: type[Exception],
    api_error: type[Exception],
):
    class FailingOperator(FakeOperator):
        def query(self) -> Iterator[ResultDataset]:
            yield from super().query()
            raise error("Query failed")

    use_operator(monkeypatch, FailingOperator())

    with pytest.raises(api_error, match="Query failed"):
        await qidors_utils.qido_find(cast(DicomServer, None), QueryDataset.create(), None, level)
