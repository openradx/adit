import logging
import multiprocessing
import subprocess
import traceback
from concurrent import futures
from typing import cast

import pglock
from django import db
from django.conf import settings
from django.db.models import F
from django.utils import timezone
from pebble import ProcessFuture, concurrent
from procrastinate import JobContext, RetryStrategy
from procrastinate.contrib.django import app

from .errors import DicomError, RetriableDicomError
from .models import DicomFolder, DicomJob, DicomTask
from .types import ProcessingResult
from .utils.db_utils import ensure_db_connection
from .utils.mail import send_mail_to_admins
from .utils.model_utils import DICOM_JOB_POST_PROCESS_LOCK
from .utils.recovery import sweep_stale_dicom_tasks
from .utils.task_utils import get_dicom_processor, get_dicom_task

logger = logging.getLogger(__name__)


@app.periodic(cron="0 7 * * *")  # every day at 7am
@app.task
def check_disk_space(*args, **kwargs):
    # TODO: Maybe only check active folders (that belong to an institute and are active
    # as a destination)
    folders = DicomFolder.objects.all()
    for folder in folders:
        size = int(subprocess.check_output(["du", "-sm", folder.path]).split()[0].decode("utf-8"))
        size = size / 1024  # convert MB to GB
        if folder.warn_size is not None and size > folder.warn_size:
            quota = "?"
            if folder.quota is not None:
                quota = folder.quota
            msg = (
                f"Low disk space of destination folder: {folder.name}\n"
                f"{size} GB of {quota} GB used."
            )
            logger.warning(msg)
            send_mail_to_admins("Warning, low disk space!", msg)


@app.periodic(cron=settings.DICOM_TASK_SWEEP_CRON)
@app.task(queueing_lock="sweep_stale_tasks")
def sweep_stale_tasks_periodic(timestamp: int) -> None:
    # A failing run just logs an error; queueing_lock keeps runs from piling up.
    sweep_stale_dicom_tasks()


DICOM_TASK_RETRY_STRATEGY = RetryStrategy(
    max_attempts=settings.DICOM_TASK_MAX_ATTEMPTS,
    wait=settings.DICOM_TASK_RETRY_WAIT,
    linear_wait=settings.DICOM_TASK_LINEAR_WAIT,
    retry_exceptions={RetriableDicomError},
)


def _run_dicom_task(
    context: JobContext,
    model_label: str,
    task_id: int,
    *,
    process_timeout: int | None = None,
):
    assert context.job

    dicom_task = get_dicom_task(model_label, task_id)

    # Claim the task with one UPDATE. Procrastinate delivers at least once, so a row can
    # arrive after another run already claimed or finished this task; then we do nothing
    # and let the row finish. A task left IN_PROGRESS by a killed worker is put back to
    # PENDING by the stale task sweep (adit/core/utils/recovery.py).
    # The claim also records which queue row runs the task: a revived task may be claimed
    # by a row it no longer points to, and the sweep and the Kill action both need the
    # real owner.
    claimed = (
        type(dicom_task)
        .objects.filter(pk=task_id, status=DicomTask.Status.PENDING)
        .update(
            status=DicomTask.Status.IN_PROGRESS,
            start=timezone.now(),
            attempts=F("attempts") + 1,
            queued_job_id=context.job.id,
        )
    )
    if not claimed:
        logger.warning(
            "%s is %s, not pending; skipping this delivery.",
            dicom_task,
            dicom_task.get_status_display(),
        )
        return
    dicom_task.refresh_from_db()

    # When the first DICOM task of a job is processed then the status of the
    # job switches from PENDING to IN_PROGRESS
    dicom_job = dicom_task.job
    if dicom_job.status == DicomJob.Status.PENDING:
        dicom_job.status = DicomJob.Status.IN_PROGRESS
        dicom_job.start = timezone.now()
        dicom_job.save()
        logger.info(f"Processing of {dicom_job} started.")

    logger.info(f"Processing of {dicom_task} started.")

    # The nested function relies on the Django setup and settings of this process,
    # which only a forked child inherits; Python 3.14 starts children with forkserver
    # by default on Linux. pebble reads the keyword "context" at runtime although its
    # type hints call it "mp_context", which pebble would silently ignore.
    @concurrent.process(  # pyright: ignore[reportCallIssue]
        timeout=process_timeout, daemon=True, context=multiprocessing.get_context("fork")
    )
    def _process_dicom_task(model_label: str, task_id: int) -> ProcessingResult:
        dicom_task = get_dicom_task(model_label, task_id)
        processor = get_dicom_processor(dicom_task)

        logger.info(f"Start processing of {dicom_task}.")
        return processor.process()

    @concurrent.thread()
    def _monitor_task(context: JobContext, future: ProcessFuture) -> None:
        while not future.done():
            if context.should_abort():
                future.cancel()
            else:
                # Returns early when the task ends, but not when it was canceled:
                # pebble doesn't notify waiters about cancel().
                futures.wait([future], timeout=settings.DICOM_TASK_CANCELED_MONITOR_INTERVAL)
        db.close_old_connections()

    try:
        future = cast(ProcessFuture, _process_dicom_task(model_label, task_id))
        _monitor_task(context, future)
        result: ProcessingResult = future.result()
        dicom_task.status = result["status"]
        dicom_task.message = result["message"]
        dicom_task.log = result["log"]
        ensure_db_connection()

    except futures.CancelledError:
        dicom_task.status = DicomTask.Status.CANCELED
        dicom_task.message = "Task was canceled."
        ensure_db_connection()

    except futures.TimeoutError:
        dicom_task.message = "Task was aborted due to timeout."
        dicom_task.status = DicomTask.Status.FAILURE
        ensure_db_connection()

    except RetriableDicomError as err:
        logger.exception("Retriable error occurred during %s.", dicom_task)

        # Cave, the the attempts of the Procrastinate job must not be the same number
        # as the attempts of the DicomTask. The DicomTask could be started by multiple
        # Procrastinate jobs (e.g. if the user canceled and resumed the same task).
        # Procrastinate's attempts is 0-indexed (counts previous attempts).
        # On attempt N, attempts = N-1. We want FAILURE on the final attempt,
        # which is when attempts + 1 >= max_attempts.
        if context.job.attempts + 1 < settings.DICOM_TASK_MAX_ATTEMPTS:
            dicom_task.status = DicomTask.Status.PENDING
            dicom_task.message = "Task failed, but will be retried."
            if dicom_task.log:
                dicom_task.log += "\n"
            dicom_task.log += str(err)
        else:
            dicom_task.status = DicomTask.Status.FAILURE
            dicom_task.message = str(err)

        ensure_db_connection()

        raise err

    except Exception as err:
        if isinstance(err, DicomError):
            logger.exception("Error during %s.", dicom_task)
        else:
            logger.exception("Unexpected error during %s.", dicom_task)

        dicom_task.status = DicomTask.Status.FAILURE
        dicom_task.message = str(err)
        if dicom_task.log:
            dicom_task.log += "\n---\n"
        dicom_task.log += traceback.format_exc()

        ensure_db_connection()

    finally:
        dicom_task.end = timezone.now()
        dicom_task.save()
        logger.info(f"Processing of {dicom_task} ended.")

        with pglock.advisory(DICOM_JOB_POST_PROCESS_LOCK):
            dicom_job.refresh_from_db()
            job_finished = dicom_job.post_process()

        if job_finished:
            logger.info(f"Processing of {dicom_job} ended.")

        # TODO: https://github.com/procrastinate-org/procrastinate/issues/1106
        db.close_old_connections()


@app.task(
    queue="dicom",
    pass_context=True,
    # TODO: Increase the priority slightly when it will be retried
    # See https://github.com/procrastinate-org/procrastinate/issues/1096
    #
    # Two-level retry strategy:
    # 1. Network layer (Stamina): Fast retries for transient failures (5-10 attempts)
    #    - Applied at DIMSE/DICOMweb connector level
    #    - Handles: connection timeouts, HTTP 503, temporary server unavailability
    # 2. Task layer (Procrastinate): Slow retries for complete operation failures
    #    - Applied here (max_attempts below)
    #    - Only triggers after network-level retries are exhausted
    #    - Retries the entire task
    retry=DICOM_TASK_RETRY_STRATEGY,
)
def process_dicom_task(context: JobContext, model_label: str, task_id: int):
    _run_dicom_task(
        context, model_label, task_id, process_timeout=settings.DICOM_TASK_PROCESS_TIMEOUT
    )
