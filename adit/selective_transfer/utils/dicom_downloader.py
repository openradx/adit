import asyncio
import logging
import threading
import time
from collections.abc import AsyncGenerator, Coroutine
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from io import BytesIO
from pathlib import Path
from stat import S_IFREG
from typing import Any

from adit_radis_shared.accounts.models import User
from adrf.views import sync_to_async
from django.conf import settings
from django.utils import timezone
from pydicom import Dataset
from rest_framework.exceptions import NotFound
from stream_zip import NO_COMPRESSION_64, async_stream_zip

from adit.core.models import DicomServer
from adit.core.types import StudyParams
from adit.core.utils.dicom_dataset import QueryDataset
from adit.core.utils.dicom_manipulator import DicomManipulator
from adit.core.utils.dicom_operator import DicomOperator
from adit.core.utils.dicom_utils import construct_download_file_path, write_dataset
from adit.core.utils.pseudonymizer import Pseudonymizer, compute_seed

logger = logging.getLogger(__name__)


class DicomDownloader:
    def __init__(self, server_id: str):
        self.server_id = server_id
        # Must be unbounded, as put_nowait would drop images when the queue is full
        self.queue = asyncio.Queue[Dataset | None]()
        self._stopped = threading.Event()
        self._operator: DicomOperator | None = None
        self._first_put_lock = threading.Lock()
        self._has_put_once = False
        self._producer_checked_event = asyncio.Event()
        self._start_consumer_event = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []
        self._download_error: Exception | None = None

    def _schedule(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        return task

    def _stop_fetching(self) -> None:
        """Stops the fetch and frees the queued images, as nobody reads them anymore."""
        self._stopped.set()
        if self._operator:
            # Cancelling the tasks doesn't stop the thread that fetches. The abort blocks for a
            # moment, so it needs a thread, too, but not one of the pool, which other fetches
            # may fill.
            threading.Thread(target=self._operator.abort, daemon=True).start()
        while not self.queue.empty():
            self.queue.get_nowait()
        # The thread that creates the ZIP may still wait for the next image
        self.queue.put_nowait(None)

    async def _cancel_pending_tasks(self) -> None:
        if not self._tasks:
            return
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def download_study(
        self,
        user: User,
        patient_id: str,
        study_uid: str,
        study_params: StudyParams,
        download_folder: Path,
    ) -> AsyncGenerator[bytes, None]:
        """Directly downloads a study from a DicomServer"""

        # Producer: Retrieves the study and puts Datasets in queue
        self._schedule(
            self.retrieve_study(
                user=user,
                patient_id=patient_id,
                study_uid=study_uid,
                study_params=study_params,
            )
        )
        # Consumer: Zips study Datasets from the async queue and yields them
        return self.zip_study(
            patient_id=patient_id,
            study_params=study_params,
            download_folder=download_folder,
        )

    async def wait_until_ready(self) -> None:
        """Blocks until the first dataset is available or an early error occurred."""

        # Set by either the first callback of fetch_study
        # Or the sentinel which will happen if fetch_study raises early
        try:
            await self._producer_checked_event.wait()
        except asyncio.CancelledError:
            # The client disconnected before the first image arrived
            self._stop_fetching()
            raise

        # Check if fetch_study raised early: re-raise the error
        # Otherwise, signal the consumer to begin streaming
        if self._download_error:
            raise self._download_error
        else:
            self._start_consumer_event.set()

    async def retrieve_study(
        self,
        user: User,
        patient_id: str,
        study_uid: str,
        study_params: StudyParams,
    ) -> None:
        """Retrieves the study for download"""

        loop = asyncio.get_running_loop()
        pseudonymizer = Pseudonymizer(seed=compute_seed(study_params["pseudonym"]))
        modifier = partial(
            DicomManipulator(pseudonymizer).manipulate,
            pseudonym=study_params["pseudonym"],
            trial_protocol_id=study_params["trial_protocol_id"],
            trial_protocol_name=study_params["trial_protocol_name"],
        )
        fetch_put_task = self._schedule(
            sync_to_async(self._fetch_put_study, thread_sensitive=False)(
                user=user,
                patient_id=patient_id,
                study_uid=study_uid,
                pseudonymize=bool(study_params["pseudonym"]),
                modifier=modifier,
                loop=loop,
            )
        )
        self._schedule(self._put_sentinel(fetch_put_task))

    def _fetch_put_study(
        self,
        user: User,
        patient_id: str,
        study_uid: str,
        pseudonymize: bool,
        modifier: partial,
        loop: asyncio.AbstractEventLoop,
    ):
        """Fetches Datasets of a study and puts them into the async queue"""

        def callback(ds: Dataset) -> None:
            # An image may still arrive while the fetch is aborted
            if self._stopped.is_set():
                return

            modifier(ds)
            # Schedules a task on the event loop that puts the dataset into the async queue
            loop.call_soon_threadsafe(self.queue.put_nowait, ds)
            # Acquires the lock and checks if another callback has already put an item in the queue
            # If not, then set the _has_put_once flag to True and then set the event
            should_signal = False
            with self._first_put_lock:
                if not self._has_put_once:
                    self._has_put_once = True
                    should_signal = True
            # Threadsafe so no need to put it inside the lock
            if should_signal:
                loop.call_soon_threadsafe(self._producer_checked_event.set)

        try:
            # Check if user can access the server
            # If not then we early exit and do not start the download
            server = DicomServer.objects.accessible_by_user(user, "source").get(id=self.server_id)
            operator = DicomOperator(server)
            self._operator = operator
            if self._stopped.is_set():
                # Too late for _stop_fetching to abort the operator
                return

            exclude_modalities = settings.EXCLUDE_MODALITIES

            if pseudonymize and exclude_modalities:
                series_list = list(
                    operator.find_series(
                        QueryDataset.create(PatientID=patient_id, StudyInstanceUID=study_uid)
                    )
                )
                for series in series_list:
                    series_uid = series.SeriesInstanceUID
                    modality = series.Modality
                    if modality in exclude_modalities:
                        continue

                    operator.fetch_series(patient_id, study_uid, series_uid, callback)
            else:
                operator.fetch_study(
                    patient_id=patient_id,
                    study_uid=study_uid,
                    callback=callback,
                )
        # Raise NotFound error if specified DicomServer is not accessible
        except DicomServer.DoesNotExist:
            raise NotFound("Invalid DICOM server.")

    async def _put_sentinel(
        self,
        fetch_put_task: asyncio.Task,
    ):
        """Inserts sentinel to the queue at the end of fetch_put_task"""
        try:
            await fetch_put_task
        # Save the raised exception from fetch_put_task,
        # which will be raised either by the barrier or returned by the consumer
        except Exception as err:
            self._download_error = err
        finally:
            # Releases barrier (wait_until_ready) early if fetch_put_task fails early
            self._producer_checked_event.set()
            # The images are put by callbacks of the event loop, which may still be pending if the
            # fetch ended at once. Put directly, the sentinel would overtake them.
            asyncio.get_running_loop().call_soon(self.queue.put_nowait, None)

    async def zip_study(
        self,
        patient_id: str,
        study_params: StudyParams,
        download_folder: Path,
    ) -> AsyncGenerator[bytes, None]:
        """Stream zips the retrieved study in the async queue"""

        async def generate_files_to_add_in_zip(executor: ThreadPoolExecutor):
            modified_at = timezone.now()
            mode = S_IFREG | 0o600

            async for buffer_gen, file_path in self._consume_queue(
                executor,
                patient_id,
                study_params,
                download_folder,
            ):
                yield (file_path, modified_at, mode, NO_COMPRESSION_64, buffer_gen)

        start_time = time.monotonic()
        # Only one item is consumed and yielded at a time from the queue
        # Thread pool will only ever use one thread, so set max_workers to 1
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            async for zipped_file in async_stream_zip(generate_files_to_add_in_zip(executor)):
                yield zipped_file
        finally:
            self._stop_fetching()
            # Always shutdown the thread pool executor
            executor.shutdown(wait=True)
            # Cancels all producer tasks
            await self._cancel_pending_tasks()
            elapsed = time.monotonic() - start_time
            logger.debug(f"Download completed in {elapsed:.2f} seconds")

    async def _consume_queue(
        self,
        executor: ThreadPoolExecutor,
        patient_id: str,
        study_params: StudyParams,
        download_folder: Path,
    ):
        """Consumes and yields the datasets from the async queue"""

        def ds_to_buffer(ds: Dataset):
            """Writes the dataset to a buffer and constructs the corresponding file path"""
            ds_buffer = BytesIO()
            write_dataset(ds, ds_buffer)
            ds_buffer.seek(0)
            try:
                file_path = construct_download_file_path(
                    ds=ds,
                    download_folder=download_folder,
                    patient_id=patient_id,
                    study_date=study_params["study_date"],
                    study_time=study_params["study_time"],
                    study_modalities=study_params["study_modalities"],
                    pseudonym=study_params["pseudonym"],
                )
            # Catch and re-raise value error raised by construct_download_file_path
            except ValueError as err:
                logger.error("Failed to construct download path: %s", err)
                raise

            return ds_buffer, str(file_path)

        async def buffer_to_gen(content: bytes):
            """Wraps dataset buffer in an async generator, expected by async_stream_zip"""
            yield content

        loop = asyncio.get_running_loop()

        # Wait for producer to either enqueue the first item or signal an early failure
        await self._start_consumer_event.wait()

        while True:
            # Waits on the queue, when a queue item is retrieved,
            # we write it to an in-memory buffer and yield it
            queue_ds = await self.queue.get()
            if queue_ds is None:
                break
            try:
                ds_buffer, file_path = await loop.run_in_executor(executor, ds_to_buffer, queue_ds)
            except ValueError as err:
                # Error while constructing the file path from the dataset
                self._download_error = err
                break
            yield buffer_to_gen(ds_buffer.getvalue()), file_path
        # Re-raise any error caught during _fetch_put_study
        if self._download_error:
            # Because we cannot change the httpresponse once it has started streaming,
            # we add an error.txt file in the downloaded zip
            err = self._download_error
            err_buf = BytesIO(f"Error during study download:\n\n{err}".encode())
            yield buffer_to_gen(err_buf.getvalue()), "error.txt"
