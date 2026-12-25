"""Runs a DICOM task in its own process, so that a hanging transfer can be killed.

The worker has threads, so it must not fork itself. Instead a fork server, a separate
process without threads, forks one child per task. It starts with the first task of the
worker and has Django loaded, so only the first task has to wait for the imports.

This module gets imported in the child to find `_process_dicom_task`. It must not import
anything at module level that needs the Django app registry.
"""

import importlib
import logging
import multiprocessing
import os
import subprocess
import tempfile
import threading
from multiprocessing.connection import Connection, wait
from multiprocessing.util import Finalize
from typing import TYPE_CHECKING, cast

from adit_radis_shared.telemetry import (
    add_otel_logging_handler,
    is_telemetry_active,
    setup_opentelemetry,
)
from pebble import ProcessFuture, concurrent

if TYPE_CHECKING:
    from ..types import ProcessingResult

logger = logging.getLogger(__name__)

PRELOAD_MODULE = "adit.core.forkserver_preload"

# The helper processes, each with the connection that keeps its task process running
_cleanups: dict[subprocess.Popen, Connection] = {}


def start_dicom_task_process(
    model_label: str, task_id: int, timeout: float | None = None
) -> ProcessFuture:
    """Process the DICOM task in a new process, which is killed on timeout or cancel."""
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload([PRELOAD_MODULE])

    # pebble reads the keyword "context" at runtime although its type hints call it
    # "mp_context", which it would silently ignore. It also ignores the context when the
    # function is passed along with the options, i.e. process(function, context=...).
    run_in_process = concurrent.process(  # pyright: ignore[reportCallIssue]
        timeout=timeout, daemon=True, context=context
    )

    temp_dir = tempfile.mkdtemp(prefix="adit_task_")
    # Only the process keeps the write end open, so the read end tells when it is gone
    process_gone, process_alive = context.Pipe(duplex=False)
    # The other way round for the process, only the worker keeps the write end open
    worker_exits, worker_runs = context.Pipe(duplex=False)
    with process_alive, worker_exits:
        with process_gone:
            _start_cleanup(temp_dir, process_gone, worker_runs)
        return cast(
            ProcessFuture,
            run_in_process(_process_dicom_task)(
                model_label, task_id, temp_dir, process_alive, worker_exits
            ),
        )


def _start_cleanup(temp_dir: str, process_gone: Connection, worker_runs: Connection) -> None:
    """Remove the images a killed process left behind, as it can't clean up itself.

    This is done by a helper process, as the worker may get killed, too.
    """
    for cleanup in list(_cleanups):
        # Another thread may start a task at the same time and remove it first
        if cleanup.poll() is not None and (finished := _cleanups.pop(cleanup, None)):
            finished.close()

    cleanup = subprocess.Popen(
        # Reading ends when the process is gone
        ["sh", "-c", 'cat; rm -rf "$1"', "sh", temp_dir],
        stdin=process_gone.fileno(),
        # Not interrupted together with the worker by Ctrl+C
        start_new_session=True,
    )
    _cleanups[cleanup] = worker_runs


def _wait_for_cleanups() -> None:
    # A process whose fork server died looks finished, so multiprocessing hasn't ended it
    for worker_runs in _cleanups.values():
        worker_runs.close()
    for cleanup in _cleanups:
        cleanup.wait()


# When the worker exits its container stops, which would kill the helper processes. The
# negative priority makes it run after multiprocessing has ended the task processes.
Finalize(None, _wait_for_cleanups, exitpriority=-1)


def _process_dicom_task(
    model_label: str,
    task_id: int,
    temp_dir: str,
    process_alive: Connection,
    worker_exits: Connection,
) -> "ProcessingResult":
    tempfile.tempdir = temp_dir
    _exit_with_worker(worker_exits)

    # Already loaded in a child of the fork server, unless preloading failed. The fork
    # server ignores an ImportError, here it is raised and reported to the worker.
    importlib.import_module(PRELOAD_MODULE)
    _setup_telemetry()

    from .task_utils import get_dicom_processor, get_dicom_task

    dicom_task = get_dicom_task(model_label, task_id)
    processor = get_dicom_processor(dicom_task)

    logger.info(f"Start processing of {dicom_task}.")
    return processor.process()


def _exit_with_worker(worker_exits: Connection) -> None:
    """Don't outlive a killed worker, whose task gets revived and run again.

    The parent of this process is the fork server, which stays alive as long as one of its
    children does. So watch the worker itself. The sentinel is also ready when the worker
    drops its last reference to this process, the connection already when it exits.
    """
    worker = multiprocessing.parent_process()
    assert worker

    def watch() -> None:
        wait([worker.sentinel, worker_exits])
        os._exit(1)

    threading.Thread(target=watch, name="worker-watchdog", daemon=True).start()


def _setup_telemetry() -> None:
    # The exporters run in threads, so the fork server can't set them up for its children.
    setup_opentelemetry()
    if is_telemetry_active():
        from django.conf import settings
        from django.utils.log import configure_logging

        add_otel_logging_handler(settings.LOGGING)
        configure_logging(settings.LOGGING_CONFIG, settings.LOGGING)
