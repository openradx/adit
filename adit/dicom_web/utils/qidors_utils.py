import logging
from typing import Literal

from adrf.views import sync_to_async

from adit.core.errors import DicomError, RetriableDicomError
from adit.core.models import DicomServer
from adit.core.utils.dicom_dataset import QueryDataset, ResultDataset
from adit.core.utils.dicom_operator import DicomOperator

from ..errors import BadGatewayApiError, ServiceUnavailableApiError

logger = logging.getLogger(__name__)


async def qido_find(
    source_server: DicomServer,
    query_ds: QueryDataset,
    limit_results: int | None,
    level: Literal["STUDY", "SERIES", "IMAGE"],
) -> list[ResultDataset]:
    operator = DicomOperator(source_server)

    if level == "STUDY":
        find = operator.find_studies
    elif level == "SERIES":
        find = operator.find_series
    elif level == "IMAGE":
        find = operator.find_images
    else:
        raise ValueError(f"Invalid QIDO-RS level: {level}.")

    try:
        # The find methods are generators that query the PACS while they are iterated, so they
        # must be consumed in the thread. Otherwise the query would block the event loop.
        results = await sync_to_async(
            lambda: list(find(query_ds, limit_results)), thread_sensitive=False
        )()
    except RetriableDicomError as err:
        logger.exception(err)
        raise ServiceUnavailableApiError(str(err))
    except DicomError as err:
        logger.exception(err)
        raise BadGatewayApiError(str(err))

    return results
