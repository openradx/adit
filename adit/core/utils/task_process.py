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
import threading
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
    return cast(ProcessFuture, run_in_process(_process_dicom_task)(model_label, task_id))


def _process_dicom_task(model_label: str, task_id: int) -> "ProcessingResult":
    _exit_when_worker_is_gone()

    # Already loaded in a child of the fork server, unless preloading failed. The fork
    # server ignores an ImportError, here it is raised and reported to the worker.
    importlib.import_module(PRELOAD_MODULE)
    _setup_telemetry()

    from .task_utils import get_dicom_processor, get_dicom_task

    dicom_task = get_dicom_task(model_label, task_id)
    processor = get_dicom_processor(dicom_task)

    logger.info(f"Start processing of {dicom_task}.")
    return processor.process()


def _exit_when_worker_is_gone() -> None:
    """Don't outlive a killed worker, whose task gets revived and run again.

    The parent of this process is the fork server, which stays alive as long as one of its
    children does. So watch the worker itself.
    """
    worker = multiprocessing.parent_process()
    assert worker

    def watch() -> None:
        worker.join()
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
