"""Runs a DICOM task in its own process, so that a hanging transfer can be killed.

The worker has threads, so it must not fork itself. Instead a fork server, a separate
process without threads, forks one child per task. It starts with the first task of the
worker and has Django loaded, so only the first task has to wait for the imports.

This module gets imported in the child to find `_process_dicom_task`. It must not import
anything at module level that needs the Django app registry.
"""

import logging
import multiprocessing
import os
import signal
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from concurrent import futures
from multiprocessing.connection import Connection
from typing import TYPE_CHECKING

from adit_radis_shared.telemetry import (
    add_otel_logging_handler,
    is_telemetry_active,
    setup_opentelemetry,
)

if TYPE_CHECKING:
    from ..types import ProcessingResult

logger = logging.getLogger(__name__)

PRELOAD_MODULE = "adit.core.forkserver_preload"

# Seconds a finished process gets to send its last telemetry. If the collector can't be
# reached, every task takes that much longer.
EXIT_TIMEOUT = 3


def run_dicom_task_process(
    model_label: str,
    task_id: int,
    *,
    timeout: float | None,
    should_abort: Callable[[], bool],
    poll_interval: float,
) -> "ProcessingResult":
    """Process the DICOM task in a new process, which is killed on timeout or abort.

    Returns or raises what the processor does, `futures.TimeoutError` or
    `futures.CancelledError`. The process and its temporary files are gone by then.
    """
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([PRELOAD_MODULE])

    receiver, sender = context.Pipe(duplex=False)
    with (
        # A killed process can't remove the downloaded images itself
        tempfile.TemporaryDirectory(prefix="adit_task_", ignore_cleanup_errors=True) as temp_dir,
        receiver,
    ):
        process = context.Process(
            target=_process_dicom_task, args=(model_label, task_id, temp_dir, sender), daemon=True
        )
        # Only the process keeps the sender open, so receiving ends when it dies
        with sender:
            process.start()
        deadline = time.monotonic() + (timeout or float("inf"))
        try:
            while not receiver.poll(min(poll_interval, deadline - time.monotonic())):
                if should_abort():
                    raise futures.CancelledError
                if time.monotonic() >= deadline:
                    raise futures.TimeoutError
            try:
                result, error, error_traceback = receiver.recv()
            except EOFError:
                raise RuntimeError("The process of the task died unexpectedly.") from None
            process.join(EXIT_TIMEOUT)
        finally:
            process.kill()
            process.join()
            # Also ends a process that looks finished, as its fork server died
            process.close()

    if error is not None:
        error.add_note(error_traceback)
        raise error
    return result


def _process_dicom_task(model_label: str, task_id: int, temp_dir: str, sender: Connection) -> None:
    # Ctrl+C also reaches this process, but the worker waits for its running tasks
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    tempfile.tempdir = temp_dir
    threading.Thread(target=_exit_with_worker, args=(temp_dir,), daemon=True).start()

    try:
        # Already loaded by the fork server, which ignores an ImportError. Here it is raised.
        from .. import forkserver_preload  # noqa: F401

        _setup_telemetry()

        from .task_utils import get_dicom_processor, get_dicom_task

        dicom_task = get_dicom_task(model_label, task_id)
        processor = get_dicom_processor(dicom_task)

        logger.info(f"Start processing of {dicom_task}.")
        sender.send((processor.process(), None, None))
    except Exception as err:
        sender.send((None, err, traceback.format_exc()))


def _exit_with_worker(temp_dir: str) -> None:
    """Don't outlive a killed worker, whose task gets revived and run again.

    The parent of this process is the fork server, which stays alive as long as one of its
    children does. So watch the worker itself.
    """
    worker = multiprocessing.parent_process()
    assert worker
    worker.join()
    # Replaces this process, so nothing gets transferred or written anymore
    os.execlp("rm", "rm", "-rf", temp_dir)


def _setup_telemetry() -> None:
    # The exporters run in threads, so the fork server can't set them up for its children.
    setup_opentelemetry()
    if is_telemetry_active():
        from django.conf import settings
        from django.utils.log import configure_logging

        add_otel_logging_handler(settings.LOGGING)
        configure_logging(settings.LOGGING_CONFIG, settings.LOGGING)
