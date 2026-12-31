# **ADIT Architecture Documentation**

This document provides a comprehensive overview of ADIT's architecture, implementation details, and key components for developers.

## System Overview

ADIT (Automated DICOM Transfer) is a full-stack web application designed for automated DICOM transfers. The system consists of a Django-based backend, PostgreSQL database, and server-side rendered web interface enhanced with HTMX for dynamic interactions.

ADIT inherits common functionality from **[ADIT Radis Shared](https://github.com/openradx/adit-radis-shared)**, a shared library that provides core components including user authentication, token-based authentication, common utilities, and shared Django applications used by both ADIT and RADIS projects.

## High-Level Architecture

The ADIT platform provides automated DICOM retrieval, transformation, and transfer through coordinated Docker containers. Users access the system via **web browser** or **ADIT Client** (Python library for programmatic access), performing operations such as creating transfer jobs, uploading DICOM files, and configuring destinations.

The system consists of three main components: a Django API server handling web UI and orchestration, a PostgreSQL database storing all persistent data and serving as the task queue, and transfer workers executing DICOM operations in the background.

## Backend Architecture

**Django Web/API Server**: Central coordination engine providing REST API endpoints, authentication, user/session management, static assets, and task orchestration. Creates job/task records in PostgreSQL and schedules background work.

**PostgreSQL Database**: System of record storing user accounts, transfer jobs, DICOM node configuration, task queue entries, execution history, and study metadata.

**Transfer Workers**: Docker containers polling PostgreSQL for tasks, executing C-GET/C-MOVE/DICOMweb operations, applying pseudonymization, and logging results.

### Procrastinate Task Queue System

ADIT uses [Procrastinate](https://procrastinate.readthedocs.io/en/stable/), a PostgreSQL-based task queue storing jobs directly in the database without external message brokers. Tasks are Python functions with decorators, supporting job scheduling, prioritization, retry logic, cancellation, and periodic (cron) tasks. Workers scale horizontally with configurable concurrency, graceful shutdown, and health monitoring.

**Tasks** (`adit/core/tasks.py`, `adit/mass_transfer/tasks.py`): `process_dicom_task` (`dicom` queue), `process_mass_transfer_task` (`mass_transfer` queue), `queue_mass_transfer_tasks` and `check_disk_space` (`default` queue), `sweep_stale_tasks_periodic` (see below). `backup_db`, `retry_stalled_jobs` and `broadcast_mail` come from `adit_radis_shared`.

DICOM tasks run in a separate process with a timeout (`DICOM_TASK_PROCESS_TIMEOUT`, 20 minutes; `MASS_TRANSFER_PROCESS_TIMEOUT` for mass transfers), see [Task process](#task-process). A `RetriableDicomError` retries the task up to `DICOM_TASK_MAX_ATTEMPTS` (3) times with linear backoff (2 → 4 → 6 minutes); transient network errors are retried first at the connector level by [stamina](https://stamina.hynek.me/).

#### Task process

`run_dicom_task_process()` (`adit/core/utils/task_process.py`) runs each DICOM task in its own child process and waits for its result, so that a hanging transfer can be killed on timeout or cancel. The worker has threads and therefore never forks itself: it starts a fork server (Python's `forkserver` start method) with its first DICOM task, which loads Django once (`adit/core/forkserver_preload.py`) and then forks one child per task.

- A child inherits nothing from the worker. It gets the model label and the ID of the task, opens its own database connection, and sets up OpenTelemetry itself. Logging is already configured by the preload, the child only adds the OpenTelemetry handler. The result or the exception goes back to the worker pickled, so an exception with its own `__init__` signature needs a `__reduce__` (see `IncompleteFetchError`).
- Code imported by the preload module must not open a database connection or start a thread, as all children would inherit it. This also applies to the logging handlers in the settings.
- A killed child can't clean up. Its temporary files are therefore in a folder that the worker creates for each task and removes when the child is gone.
- When the worker dies, even by SIGKILL, its children end themselves and remove their folder, and the fork server follows. This doesn't work when the whole container is killed, so some images may stay in the stopped container.
- A finished child gets up to 3 seconds to send its last telemetry (`EXIT_TIMEOUT`).
- In tests, a mock or a changed setting does not reach the child. `ExampleProcessor` (`adit/core/tests/example_app/processors.py`) is controlled through the task in the database instead.

#### Task recovery

A worker claims a task with one conditional `PENDING → IN_PROGRESS` UPDATE that records the Procrastinate row in `DicomTask.queued_job`, so a duplicate delivery is skipped. If the worker dies, the task stays `IN_PROGRESS` until the stale task sweep (`adit/core/utils/recovery.py`) puts it back to `PENDING` (or `CANCELED` for a canceling job) and re-queues it. The sweep catches every `IN_PROGRESS` task whose queue row is gone, finished, or whose worker sent no heartbeat for `DICOM_TASK_STALLED_WORKER_GRACE_SECONDS` (default 30). It runs before every `bg_worker` start (`./manage.py sweep_stale_tasks`) and on `DICOM_TASK_SWEEP_CRON` (default every minute).

## Orthanc Integration

ADIT uses [Orthanc](https://www.orthanc-server.com/index.php) (open-source DICOM server) as a development and testing tool. Bundled Orthanc instances provide mock PACS environments for local development, automated testing, and protocol validation. Supports full DIMSE (C-FIND, C-MOVE, C-GET, C-STORE) and DICOMweb (WADO-RS, QIDO-RS, STOW-RS) protocols.

## DICOM Libraries

**[pydicom](https://pydicom.github.io/)**: Python library for reading, modifying, and writing DICOM files. ADIT uses it to work with DICOM datasets in memory (e.g., `from pydicom import Dataset`), parse DICOM tags, and convert DICOM data to other formats.

**[pynetdicom](https://pydicom.github.io/)**: Python implementation of DICOM networking protocols. ADIT uses it to communicate with remote PACS servers over the network—sending query requests (C-FIND), retrieving images (C-GET/C-MOVE), and accepting incoming DICOM transfers (C-STORE). It handles the low-level network communication while pydicom handles the DICOM file data.

**[dicognito](https://pypi.org/project/dicognito/)**: DICOM anonymization library used for pseudonymization of patient data. ADIT leverages **dicognito** to remove identifying information from DICOM headers, replace patient names/IDs with pseudonyms, and maintain consistency across multiple studies for the same patient. Under the hood, **dicognito** uses **pydicom**.

## Frontend Architecture

Server-side rendered with Django templates, [Cotton](https://django-cotton.com) components (`templates/cotton/` of an app or of adit-radis-shared) and HTMX for dynamic interactions. Uses Bootstrap 5 for styling and Alpine.js for interactive components.

**ADIT Client**: Python package (`adit-client`) for programmatic API access, supporting automated DICOM operations and returning pydicom datasets.

## Docker Container Architecture

ADIT runs as multiple Docker containers that work together. In development, you work inside a VS Code **dev container** that provides a consistent toolchain; it mounts the host's Docker socket (Docker outside of Docker), so the application containers run on the host's Docker daemon next to the dev container and can be managed from within it.

### Container Types

The Compose project is named `adit_dev` in development and `adit_prod` in production, so the containers are called `adit_dev-<service>-1` (`adit_prod-<service>-1`). A linked git worktree runs as its own project, `adit_wt<N>_<name>`, on shifted host ports (see "Git Worktrees" in `AGENTS.md`). All app services share one image and are configured by `docker-compose.base.yml` plus `docker-compose.dev.yml` or `docker-compose.prod.yml`.

**Web Container (`adit_dev-web-1`)**: Runs Django application serving web UI and REST API. Port 8000, published on the host only in development. Handles authentication, serves static files, enqueues tasks, and manages database connections. Can run with several replicas in production (`WEB_REPLICAS`).

**Proxy Container (`adit_prod-proxy-1`)**: Production-only [Caddy](https://caddyserver.com/) server on ports 80/443 that terminates TLS and distributes the requests to the web replicas (see `caddy/Caddyfile`).

**Init Container (`adit_dev-init-1`)**: One-shot service that waits until PostgreSQL is healthy and then runs `migrate`, `create_superuser` and `retry_stalled_jobs`, in production also `collectstatic`. In development it also creates example data and populates the Orthanc servers. The web, worker and receiver containers start after it succeeded.

**PostgreSQL Container (`adit_dev-postgres-1`)**: PostgreSQL 17 database storing all data (users, jobs, tasks, logs, Procrastinate queue). Port 5432. Uses Docker volumes for persistence.

**Default Worker Container (`adit_dev-default_worker-1`)**: Processes background tasks in the `default` queue: disk space checks, database backups, `queue_mass_transfer_tasks`, `retry_stalled_jobs`, and the periodic stale task sweep.

**DICOM Worker Container (`adit_dev-dicom_worker-1`)**: Executes DICOM transfer tasks from the `dicom` queue. Multiple instances can run for scaling (`DICOM_WORKER_REPLICAS`).

**Mass Transfer Worker Container (`adit_dev-mass_transfer_worker-1`)**: Executes mass transfer tasks from the `mass_transfer` queue (`MASS_TRANSFER_WORKER_REPLICAS`).

Every worker runs `./manage.py sweep_stale_tasks` before starting `bg_worker`.

**C-STORE Receiver Container (`adit_dev-receiver-1`)**: Accepts incoming DICOM data from C-MOVE operations. Ports: 11112 (DICOM, published as `RECEIVER_DEV_PORT` (11122) on the host in development and as `RECEIVER_PORT` in production), 14638 (file transmit). Forwards data to workers via TCP.

**Orthanc Containers (`adit_dev-orthanc1-1`, `adit_dev-orthanc2-1`)**: Development PACS instances for testing. Official Orthanc image. DICOM ports 7501/7502 (published on the host in development only, as `ORTHANC1_DEV_PORT`/`ORTHANC2_DEV_PORT`); their HTTP/DICOMweb ports 6501/6502 are internal and reachable in the web UI through a reverse proxy. Uses SQLite for development.

## Application Architecture

### Core Django Apps Structure

#### **Core App** (`adit.core`)

- **Purpose**: Foundation services and shared components
- **Components**: User management, DICOM node configuration, base models, utilities
- **Key Features**: Authentication, authorization, DICOM server management

#### **Transfer Apps**

- **Batch Transfer** (`adit.batch_transfer`): Bulk data transfer operations
- **Selective Transfer** (`adit.selective_transfer`): Individual study transfers
- **Mass Transfer** (`adit.mass_transfer`): Filter-driven export of every matching series in a date range. A `MassTransferJob` (date range, partition granularity, filters, pseudonymization settings) is split into one `MassTransferTask` per daily or weekly partition, and each discovered series is tracked as a `MassTransferVolume`. Runs on its own `mass_transfer` queue.

#### **Exploration & Discovery**

- **DICOM Explorer** (`adit.dicom_explorer`): Interactive DICOM data browsing
- **Batch Query** (`adit.batch_query`): Bulk DICOM server queries

#### **Upload System** (`adit.upload`)

- **File Upload**: Direct DICOM file upload to ADIT

#### **DICOMweb API** (`adit.dicom_web`)

- **Server-side DICOMweb**: QIDO-RS (query), WADO-RS (retrieve, also as NIfTI), and STOW-RS (store) endpoints in front of the configured DICOM servers, used by the ADIT Client. `DicomWebSettings` carries the `can_query`, `can_retrieve`, and `can_store` permissions; `APIUsage` records request counts and transferred bytes per user.

## Primary Models

### User Management

- **Users & Groups**: Django authentication (provided by `adit_radis_shared.accounts`) with group-based access. Each user has an active group, and `DicomNodeGroupAccess` records per group which DICOM nodes may be used as source and/or destination; the active group determines which nodes a user can pick.

- **Permissions**: Fine-grained access control via Django model permissions: `can_process_urgently` (jobs), `can_transfer_unpseudonymized` (transfer jobs), `selective_transfer.can_download_study`, `dicom_web.can_query` / `can_retrieve` / `can_store`, `upload.can_upload_data`, and `dicom_explorer.query_dicom_server`.

### Transfer Operations

Transfer Jobs define transfer operations with owner and status tracking, containing one or more Transfer Tasks that specify study/series/instance operations. Each task progresses through the `DicomTask.Status` states `PENDING`, `IN_PROGRESS`, `CANCELED`, `SUCCESS`, `WARNING`, or `FAILURE`. The job status (`DicomJob.Status`: `UNVERIFIED`, `PENDING`, `IN_PROGRESS`, `CANCELING`, `CANCELED`, `SUCCESS`, `WARNING`, `FAILURE`) is derived from its tasks by `post_process()`: a job with pending tasks is `PENDING`, with running tasks `IN_PROGRESS`, and once all tasks are finished the combination of successful, warning, failed, and canceled tasks decides the final status.

### DICOM Configuration

DICOM Servers represent remote PACS/Orthanc instances, with DICOM Nodes defining source and destination configurations. The system supports both DIMSE protocols (C-FIND, C-GET, C-MOVE, C-STORE) and DICOMweb REST APIs (QIDO-RS, WADO-RS, STOW-RS). Of the DIMSE operations, C-GET is preferred over C-MOVE for downloads, as the worker gets the data directly from the server.

With C-MOVE, the server sends the data to ADIT's C-STORE SCP in a separate container (Receiver), which forwards it over TCP to the worker (`FileTransmitServer` and `FileTransmitClient` in `adit/core/utils/file_transmit.py`):

- **Routing:** the receiver routes each image by its StudyInstanceUID to the workers subscribed to that study, as a PACS may send from another AE title than it is queried with. A worker that fetches one series is sent only that series' images, so the others stay for their own fetch, and it takes each image once. A server's `accepted_calling_ae_titles` restricts the calling AE titles it takes images from, which keeps out copies of the study from other PACS (AE titles aren't authenticated, so not a sender using an accepted one).
- **Connections:** each worker connection has its own send queue, so a slow worker only delays itself; one that stops reading is disconnected after `FILE_TRANSMIT_WRITE_TIMEOUT`.
- **C-MOVE:** the worker sends it only once the receiver acknowledged its subscription, and aborts it only when neither a response nor an image arrived for the DIMSE timeout, as a PACS need not send Pending responses.
- **Completeness:** a download is checked against the images its IMAGE-level C-FIND listed and the number of images the PACS reports as sent, which also reveals a capped C-FIND. For a server without `image_level_find_support`, it is checked against each series' `NumberOfSeriesRelatedInstances` and the number reported as sent instead. A series without a count is expected to hold one image at least, so when the PACS reports neither count, further missing images go unnoticed.
- **Delivery confirmation:** after a C-MOVE the worker sends a `sync` request, which the receiver answers once it forwarded everything it got before, so a receiver backlog doesn't count as missing. As some PACS send images after their final C-MOVE response, missing images are then waited for up to `C_MOVE_DOWNLOAD_TIMEOUT`.
- **Re-fetch:** missing images are requested again, one IMAGE-level C-MOVE each (one SERIES-level C-MOVE per short series without the list), for up to `C_MOVE_REFETCH_ATTEMPTS` rounds. When nothing arrived or more than `C_MOVE_REFETCH_MAX_MISSING_PERCENT` is missing, the download fails right away with a `RetriableDicomError` and is retried as a whole. Images still missing after the re-fetch raise an `IncompleteFetchError` (only a warning with `C_MOVE_FAIL_ON_INCOMPLETE=false`).
- **Spool:** the receiver keeps files no worker took, e.g. while a worker restarted, for `RECEIVER_SPOOL_TTL` up to `RECEIVER_SPOOL_MAX_SIZE`, and replays them to the next worker that subscribes to their study (to a series fetch only those of its series), followed by a `synced` with the token `replay`. With the list, the worker waits for it and, when few enough images are missing to re-fetch them and each series' `NumberOfSeriesRelatedInstances` confirms the list, requests only those instead of the whole C-MOVE. The spool is lost when the receiver restarts.

## Related Projects

- **ADIT Radis Shared**: Common library providing authentication, utilities, and shared Django apps for ADIT and RADIS

---
