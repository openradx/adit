import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent import futures
from multiprocessing import forkserver
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pebble.common
import pytest
from pebble.common.process import launch_process
from procrastinate import JobContext
from procrastinate.contrib.django.models import ProcrastinateJob
from pytest_mock import MockerFixture

from adit.core.errors import DicomError, IncompleteFetchError, RetriableDicomError
from adit.core.models import DicomJob, DicomTask
from adit.core.tasks import _run_dicom_task
from adit.core.utils.model_utils import get_model_label
from adit.core.utils.task_process import PRELOAD_MODULE, start_dicom_task_process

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


@pytest.mark.django_db(transaction=True)
def test_returns_the_result_of_the_processor():
    task = _create_task("succeed")

    result = start_dicom_task_process(MODEL_LABEL, task.pk, timeout=30).result()

    assert result == {"status": DicomTask.Status.SUCCESS, "message": "Success!", "log": "Log"}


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
    task = _create_task(behavior)

    error = start_dicom_task_process(MODEL_LABEL, task.pk, timeout=30).exception()

    assert type(error) is error_type
    assert str(error) == message


@pytest.mark.django_db(transaction=True)
def test_run_dicom_task_kills_the_process_on_timeout(settings, mocker: MockerFixture):
    task = _create_task("hang")
    processes = []

    def launch_and_wait(*args, **kwargs):
        processes.append(launch_process(*args, **kwargs))
        # The timeout starts afterwards. Before it hangs, SIGTERM would end the process.
        _wait_until(lambda: _is_hanging(task))
        return processes[0]

    mocker.patch.object(pebble.common, "launch_process", launch_and_wait)

    _run_dicom_task(_make_context(settings, lambda: False), MODEL_LABEL, task.pk, process_timeout=1)

    [process] = processes
    assert process.exitcode == -signal.SIGKILL
    assert not _is_running(process.pid)
    task.refresh_from_db()
    assert task.status == DicomTask.Status.FAILURE
    assert task.message == "Task was aborted due to timeout."


@pytest.mark.django_db(transaction=True)
def test_run_dicom_task_kills_the_process_on_cancel(settings, mocker: MockerFixture):
    settings.DICOM_TASK_CANCELED_MONITOR_INTERVAL = 0
    task = _create_task("hang")
    launch_process = mocker.spy(pebble.common, "launch_process")
    context = _make_context(settings, lambda: _is_hanging(task))

    _run_dicom_task(context, MODEL_LABEL, task.pk, process_timeout=30)

    task.refresh_from_db()
    assert task.status == DicomTask.Status.CANCELED
    assert task.message == "Task was canceled."
    # The process gets killed in the background
    _wait_until(lambda: not _is_running(launch_process.spy_return.pid))


@pytest.mark.django_db(transaction=True)
def test_temporary_files_of_a_killed_process_are_removed(mocker: MockerFixture):
    task = _create_task("hang")
    mkdtemp = mocker.spy(tempfile, "mkdtemp")
    future = start_dicom_task_process(MODEL_LABEL, task.pk, timeout=30)
    # A starting fork server creates another one afterwards
    temp_dir = Path(mkdtemp.spy_return_list[0])
    _wait_until(lambda: _is_hanging(task))
    assert list(temp_dir.iterdir())

    future.cancel()

    _wait_until(lambda: not temp_dir.exists())


@pytest.mark.django_db(transaction=True)
def test_nothing_is_left_behind_when_the_worker_gets_killed(tmp_path: Path):
    task = _create_task("hang")
    script = (
        "import django; django.setup()\n"
        "from adit.core.utils.task_process import start_dicom_task_process\n"
        f"start_dicom_task_process({MODEL_LABEL!r}, {task.pk}).result()\n"
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=os.environ | {"TMPDIR": str(tmp_path)},
    )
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
def test_worker_removes_temporary_files_before_it_exits(tmp_path: Path):
    task = _create_task("hang")
    # Without waiting for it the worker would be gone long before
    slow_rm = tmp_path / "rm"
    slow_rm.write_text('#!/bin/sh\nsleep 2\nexec /bin/rm "$@"\n')
    slow_rm.chmod(0o755)
    script = (
        "import django; django.setup()\n"
        "from adit.core.utils.task_process import start_dicom_task_process\n"
        f"future = start_dicom_task_process({MODEL_LABEL!r}, {task.pk})\n"
        "input()\n"
        "future.cancel()\n"
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        text=True,
        env=os.environ | {"TMPDIR": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )
    try:
        _wait_until(lambda: _is_hanging(task))
        [temp_dir] = tmp_path.glob("adit_task_*")

        worker.communicate("\n", timeout=30)

        assert not temp_dir.exists()
    finally:
        worker.kill()
        worker.wait()


@pytest.mark.django_db(transaction=True)
def test_worker_can_exit_after_the_fork_server_died(tmp_path: Path):
    # The running process looks finished to the worker, so multiprocessing doesn't end it
    task = _create_task("hang")
    script = (
        "import django; django.setup()\n"
        "import os, signal\n"
        "from multiprocessing import forkserver\n"
        "from adit.core.utils.task_process import start_dicom_task_process\n"
        f"future = start_dicom_task_process({MODEL_LABEL!r}, {task.pk})\n"
        "input()\n"
        "os.kill(forkserver._forkserver._forkserver_pid, signal.SIGKILL)\n"
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        text=True,
        env=os.environ | {"TMPDIR": str(tmp_path)},
    )
    try:
        _wait_until(lambda: _is_hanging(task))

        worker.communicate("\n", timeout=20)

        assert not list(tmp_path.glob("adit_task_*"))
    finally:
        worker.kill()
        worker.wait()


@pytest.mark.django_db(transaction=True)
def test_process_ends_when_canceled_after_its_fork_server_died(mocker: MockerFixture):
    # Without its fork server the process looks finished to the worker, so pebble doesn't
    # kill it
    task = _create_task("hang")
    launch_process = mocker.spy(pebble.common, "launch_process")
    future = start_dicom_task_process(MODEL_LABEL, task.pk, timeout=30)
    pid = launch_process.spy_return.pid
    _wait_until(lambda: _is_hanging(task))
    fork_server_pid = forkserver._forkserver._forkserver_pid  # type: ignore
    os.kill(fork_server_pid, signal.SIGKILL)

    future.cancel()
    with pytest.raises(futures.CancelledError):
        future.result()
    # Drop the references of the spy, as the process ends when the worker drops its own
    launch_process.spy_return = None
    launch_process.spy_return_list = []

    _wait_until(lambda: not _is_running(pid))

    # The next task gets a new fork server
    succeeding_task = _create_task("succeed")
    result = start_dicom_task_process(MODEL_LABEL, succeeding_task.pk, timeout=30).result()
    assert result["status"] == DicomTask.Status.SUCCESS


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
