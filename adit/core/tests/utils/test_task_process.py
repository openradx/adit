import multiprocessing
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent import futures
from http.server import BaseHTTPRequestHandler, HTTPServer
from multiprocessing import forkserver
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from procrastinate import JobContext
from procrastinate.contrib.django.models import ProcrastinateJob

from adit.core.errors import DicomError, IncompleteFetchError, RetriableDicomError
from adit.core.models import DicomJob, DicomTask
from adit.core.tasks import _run_dicom_task
from adit.core.types import ProcessingResult
from adit.core.utils.model_utils import get_model_label
from adit.core.utils.task_process import PRELOAD_MODULE, run_dicom_task_process

from ..example_app.factories import ExampleTransferJobFactory, ExampleTransferTaskFactory
from ..example_app.models import ExampleTransferTask
from ..example_app.processors import HANGING_MESSAGE

MODEL_LABEL = get_model_label(ExampleTransferTask)


def _create_task(behavior: str) -> ExampleTransferTask:
    return ExampleTransferTaskFactory.create(
        status=DicomTask.Status.PENDING,
        job=ExampleTransferJobFactory.create(status=DicomJob.Status.PENDING),
        patient_id=behavior,
    )


def _is_hanging(task: ExampleTransferTask) -> bool:
    return ExampleTransferTask.objects.filter(pk=task.pk, message=HANGING_MESSAGE).exists()


def _wait_until(condition: Callable[[], bool], timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "Timed out"
        time.sleep(0.05)


def _is_running(pid: int) -> bool:
    # A killed process whose parent is gone may stay a zombie, as the main process of the
    # container doesn't reap it
    ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    state = ps.stdout.strip()
    return bool(state) and not state.startswith("Z")


def _make_context(settings, should_abort: Callable[[], bool]) -> JobContext:
    settings.PROCRASTINATE_READONLY_MODELS = False
    row = ProcrastinateJob.objects.create(
        queue_name="dicom",
        task_name="adit.core.tasks.process_dicom_task",
        priority=0,
        args={},
        status="doing",
        attempts=0,
        abort_requested=False,
    )
    job = SimpleNamespace(attempts=0, id=row.pk)
    return cast(JobContext, SimpleNamespace(job=job, should_abort=should_abort))


def _run(
    task: ExampleTransferTask,
    timeout: float = 30,
    should_abort: Callable[[], bool] = lambda: False,
    poll_interval: float = 0.1,
) -> ProcessingResult:
    return run_dicom_task_process(
        MODEL_LABEL,
        task.pk,
        timeout=timeout,
        should_abort=should_abort,
        poll_interval=poll_interval,
    )


def _start_worker(task: ExampleTransferTask, **env: str) -> subprocess.Popen[str]:
    script = (
        "import django; django.setup()\n"
        "from adit.core.utils.task_process import run_dicom_task_process\n"
        f"run_dicom_task_process({MODEL_LABEL!r}, {task.pk}, timeout=None,\n"
        "    should_abort=lambda: False, poll_interval=1)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=os.environ | env,
    )


@pytest.fixture
def temp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The folder in which the temporary folders of the tasks are created."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.mark.django_db(transaction=True)
def test_returns_the_result_without_waiting_for_the_poll_interval(temp_path: Path):
    def should_abort() -> bool:
        raise AssertionError("Checked before the poll interval elapsed")

    result = _run(_create_task("succeed"), should_abort=should_abort, poll_interval=30)

    assert result == {"status": DicomTask.Status.SUCCESS, "message": "Success!", "log": "Log"}
    assert not list(temp_path.glob("adit_task_*"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "behavior,error_type,message",
    [
        ("raise-dicom-error", DicomError, "Permanent error!"),
        ("raise-retriable", RetriableDicomError, "Retriable error!"),
        (
            "raise-incomplete-fetch",
            IncompleteFetchError,
            "1 of 4 images of study 1.2.3 could not be fetched with C-MOVE.",
        ),
    ],
)
def test_error_keeps_its_type_and_message(behavior: str, error_type: type, message: str):
    with pytest.raises(error_type) as exc_info:
        _run(_create_task(behavior))

    assert exc_info.type is error_type
    assert str(exc_info.value) == message
    # Shows where it was raised in the process
    assert "processors.py" in exc_info.value.__notes__[0]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "ending,status,message",
    [
        ("timeout", DicomTask.Status.FAILURE, "Task was aborted due to timeout."),
        ("cancel", DicomTask.Status.CANCELED, "Task was canceled."),
        ("crash", DicomTask.Status.FAILURE, "The process of the task died unexpectedly."),
    ],
)
def test_nothing_is_left_behind_when_the_process_gets_killed(
    settings, temp_path: Path, ending: str, status: str, message: str
):
    settings.DICOM_TASK_CANCELED_MONITOR_INTERVAL = 0.1
    task = _create_task("hang")
    pids: list[int] = []

    def should_abort() -> bool:
        if pids or not _is_hanging(task):
            return False
        [process] = multiprocessing.active_children()
        assert process.pid
        pids.append(process.pid)
        assert list(temp_path.glob("adit_task_*/*"))
        if ending == "crash":
            os.kill(process.pid, signal.SIGKILL)
        return ending == "cancel"

    # The timeout must be long enough for the process to start
    process_timeout = 8 if ending == "timeout" else 30
    context = _make_context(settings, should_abort)
    _run_dicom_task(context, MODEL_LABEL, task.pk, process_timeout=process_timeout)

    assert not _is_running(pids[0])
    assert not list(temp_path.glob("adit_task_*"))
    task.refresh_from_db()
    assert task.status == status
    assert task.message == message


@pytest.mark.django_db(transaction=True)
def test_timeout_does_not_wait_for_the_poll_interval():
    start = time.monotonic()

    with pytest.raises(futures.TimeoutError):
        _run(_create_task("hang"), timeout=1, poll_interval=30)

    assert time.monotonic() - start < 15


@pytest.mark.django_db(transaction=True)
def test_nothing_is_left_behind_when_the_worker_gets_killed(tmp_path: Path):
    task = _create_task("hang")
    worker = _start_worker(task, TMPDIR=str(tmp_path))
    try:
        _wait_until(lambda: _is_hanging(task))
        assert list(tmp_path.glob("adit_task_*/*"))
    finally:
        worker.kill()

    # The fork server and the task process inherited the pipe, so reading it only ends when
    # they are gone as well
    output, _ = worker.communicate(timeout=10)

    assert not list(tmp_path.glob("adit_task_*"))
    # The process also has its logging set up
    assert f"Start processing of {task}." in output


@pytest.mark.django_db(transaction=True)
def test_process_ends_when_canceled_after_its_fork_server_died(temp_path: Path):
    task = _create_task("hang")
    pids: list[int] = []

    def should_abort() -> bool:
        if not _is_hanging(task):
            return False
        [process] = multiprocessing.active_children()
        assert process.pid
        pids.append(process.pid)
        os.kill(forkserver._forkserver._forkserver_pid, signal.SIGKILL)  # type: ignore
        # From now on the process looks finished, so killing it does nothing
        _wait_until(lambda: not process.is_alive())
        return True

    with pytest.raises(futures.CancelledError):
        _run(task, should_abort=should_abort)

    _wait_until(lambda: not _is_running(pids[0]))
    assert not list(temp_path.glob("adit_task_*"))

    # The next task gets a new fork server
    assert _run(_create_task("succeed"))["status"] == DicomTask.Status.SUCCESS


@pytest.mark.django_db(transaction=True)
def test_tasks_run_in_parallel(temp_path: Path):
    tasks = [_create_task("succeed") for _ in range(8)]

    with futures.ThreadPoolExecutor(len(tasks)) as executor:
        results = list(executor.map(_run, tasks))

    assert [result["status"] for result in results] == [DicomTask.Status.SUCCESS] * len(tasks)
    assert not list(temp_path.glob("adit_task_*"))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("behavior", ["succeed", "raise"])
def test_process_sends_its_telemetry_before_it_ends(behavior: str):
    bodies: list[bytes] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args) -> None:
            pass

    task = _create_task(behavior)
    with HTTPServer(("127.0.0.1", 0), Collector) as collector:
        threading.Thread(target=collector.serve_forever).start()
        try:
            endpoint = f"http://127.0.0.1:{collector.server_port}"
            worker = _start_worker(task, OTEL_EXPORTER_OTLP_ENDPOINT=endpoint)
            worker.communicate(timeout=30)
        finally:
            collector.shutdown()

    assert any(f"Start processing of {task}.".encode() in body for body in bodies)


def test_fork_server_has_no_threads_and_no_database_connection():
    script = (
        f"import {PRELOAD_MODULE}, os, threading\n"
        "from django.db import connections\n"
        "assert [c.connection for c in connections.all()] == [None]\n"
        "assert threading.active_count() == 1\n"
        # Includes the threads of native libraries
        "if os.path.isdir('/proc/self/task'): assert len(os.listdir('/proc/self/task')) == 1\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True, timeout=30)
