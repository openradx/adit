# Admin Guide

The Admin Guide is intended for system administrators and technical staff responsible for configuring, and maintaining ADIT for DICOM data transfer.

## Installation

On the server ADIT lives in a production folder (e.g. `adit_prod`) that holds the checkout and the `.env` file:

```terminal
git clone https://github.com/openradx/adit.git adit_prod
cd adit_prod
uv sync
cp ./example.env ./.env  # set ENVIRONMENT=production and adjust the variables (see below)
uv run cli compose-pull  # pulls the Docker image (ADIT_IMAGE, default ghcr.io/openradx/adit:latest)
uv run cli compose-up  # starts the containers in the background
```

### Environment Variables

All settings are read from `.env`; the comments in `example.env` describe every variable. For production at least set:

- `ENVIRONMENT=production`
- Secrets: `DJANGO_SECRET_KEY`, `POSTGRES_PASSWORD`, `TOKEN_AUTHENTICATION_SALT`, `SUPERUSER_PASSWORD`, `SUPERUSER_AUTH_TOKEN` (generate with `uv run cli generate-django-secret-key`, `generate-secure-password`, `generate-auth-token`)
- Hosts: `DJANGO_ALLOWED_HOSTS` (must include `localhost`, as the health check uses it), `DJANGO_CSRF_TRUSTED_ORIGINS`, `SITE_DOMAIN`
- DICOM: `CALLING_AE_TITLE`, `RECEIVER_AE_TITLE` (both required), `RECEIVER_PORT`
- SSL: `SSL_SERVER_CERT_FILE`, `SSL_SERVER_KEY_FILE`, `SSL_SERVER_CHAIN_FILE` (`uv run cli generate-certificate-chain` builds the chain from your CA-signed certificate)
- Email: `DJANGO_EMAIL_URL`, `DJANGO_SERVER_EMAIL`, `DJANGO_ADMIN_EMAIL`, `SUPPORT_EMAIL`
- Folders: `MOUNT_DIR` (download folders, see [Folder Management](#folder-management)), `BACKUP_DIR`
- `ANONYMIZATION_SEED`: the secret from which the DICOM Upload derives its pseudonymized values. It must be random and have at least 32 characters (e.g. from `uv run cli generate-auth-token`), otherwise ADIT doesn't start in production. Keep it: after a change, new uploads no longer fit to earlier ones of the same patient. Only when updating from ADIT 0.56 or older, set a new value once: those versions sent it to the browser of everyone who opened the upload page. After this update, new uploads don't fit to earlier ones in any case, even with the old value

Optional tuning: `WEB_REPLICAS`, `DICOM_WORKER_REPLICAS`, `MASS_TRANSFER_WORKER_REPLICAS` (service scaling), `EXCLUDE_MODALITIES` (modalities skipped in pseudonymized web transfers, default `PR,SR`), `PSEUDONYMIZATION_SALT` (a secret that makes the same pseudonym always lead to the same replaced UIDs and date shift, see the [FAQ](faq.md); the mapping is shared by all users, so pseudonyms must be unique per project and hard to guess; it must be random and have at least 32 characters, e.g. from `uv run cli generate-auth-token`, as recipients of the data could otherwise find it by trying and recover original IDs and dates; use another value than for `ANONYMIZATION_SEED`; never change it afterwards), `BACKUP_CRON`, `DICOM_TASK_STALLED_WORKER_GRACE_SECONDS` and `DICOM_TASK_SWEEP_CRON` (see [Worker Crash Recovery](#worker-crash-recovery)), `C_MOVE_REFETCH_ATTEMPTS`, `C_MOVE_REFETCH_MAX_MISSING_PERCENT` and `C_MOVE_FAIL_ON_INCOMPLETE` (re-fetching images a C-MOVE missed, up to which share of missing images, and whether a still incomplete download fails or only warns), `MASS_TRANSFER_MAX_SERIES_PER_JOB` (series one mass transfer job can transfer, default `500000`, at most `1000000`), `RECEIVER_SPOOL_TTL` and `RECEIVER_SPOOL_MAX_SIZE` (how long and up to which total size the receiver keeps C-MOVE images no worker took, e.g. while a worker restarts, on the Docker data disk; 0 disables it), `ADIT_IMAGE` and `STACK_NAME` (a second stack such as staging on the same host).

!!! warning "No quotes or variables in .env"
    Values must not be wrapped in quotes; they are passed to the containers as part of the value, and `compose-up` refuses to run when it finds any. Variables like `${HOME}` are not replaced, so write out the paths. Comments must be on their own line: in `POSTGRES_PASSWORD=secret # comment` the comment becomes part of the password for some of the containers, and the database rejects it.

## Updating ADIT

1. **Verify no active jobs**: **Admin Section** → **Job Overview** (`/admin-section/`) shows nothing pending or in progress
2. **Enable maintenance mode**: In Django Admin, **Common** → **Project settings**, check "Maintenance" and save
3. **Navigate to the production folder** (e.g. `adit_prod`)
4. **Backup database**: `uv run cli db-backup`
5. **Stop the containers**: `uv run cli compose-down`
6. **Pull latest changes**: `git pull origin main`
7. **Update environment**: Compare `example.env` with your `.env` and add new or changed variables. Keep `STACK_NAME` unchanged, otherwise a second stack is deployed next to the old one
8. **Pull Docker images**: `uv run cli compose-pull`
9. **Start the containers**: `uv run cli compose-up` (returns when the migrations are done and the web service is healthy)
10. **Disable maintenance mode**: Uncheck "Maintenance" in **Project settings** and save

!!! danger "Do not remove the volumes"
    `uv run cli compose-down -- -v` deletes the volumes including the database. In production you must type the name of the stack to confirm it.

### Worker Crash Recovery

When a worker dies while a task is in progress, the task stays `In Progress` until a periodic sweep (every minute by default, `DICOM_TASK_SWEEP_CRON`; also at every worker start) puts it back to `Pending` once its worker has sent no heartbeat for `DICOM_TASK_STALLED_WORKER_GRACE_SECONDS` (30 s by default). No manual intervention is needed; a task that stays `In Progress` much longer than that means the worker is alive but blocked.

## Migrating from Docker Swarm

Earlier versions ran as a Docker Swarm stack. They now run with Docker Compose, which needs Docker Engine 25 and Docker Compose 2.30 or later. The volumes, and with them the database, are kept as long as `STACK_NAME` stays the same. Follow the update steps above with these differences:

1. **Check the new image** before you stop anything: `docker pull ghcr.io/openradx/adit:latest`, then `docker image inspect -f '{{ index .Config.Labels "org.opencontainers.image.version" }}' ghcr.io/openradx/adit:latest` must show a version newer than 0.53.0 (use your own image if you set `ADIT_IMAGE`). Older images don't work behind the new proxy, and the site would stay down.
2. **Remove the Swarm stack** in step 5 with `docker stack rm adit_prod` (or `uv run cli stack-rm` before pulling the changes). If you set your own `STACK_NAME`, e.g. for a staging stack, use it instead of `adit_prod`, otherwise you stop the wrong stack. Wait until `docker ps` lists none of its containers anymore. Two PostgreSQL servers on the same volume would corrupt the database, so `compose-up` refuses to run while the Swarm stack is up.
3. **Renew `docker-compose.override.yml`** from `docker-compose.override.yml.example` if you use the observability overlay. If `docker network inspect openradx-observability` shows an overlay network, it must be attachable (`"Attachable": true`), otherwise recreate it.
4. **Clean up `.env`**: `WAIT_POSTGRES_TIMEOUT` is no longer used.
5. **Check the proxy**: Unlike Swarm, Compose passes the proxies in `~/.docker/config.json` to the containers. Requests to DICOMweb servers then go through this proxy unless the host is excluded. If you don't want that, set the proxy variables in `.env` as described in `example.env`.
6. **Adjust your own scripts** that address containers by name: `adit_prod_web.1.<id>` is now `adit_prod-web-1`.

!!! note "Already pulled the changes?"
    The running Swarm stack is not affected by the new files, so there is no need to go back. But the updated CLI no longer finds its containers: `db-backup` stops with "Web container is not running", `compose-down` does not stop the stack, and `stack-rm` no longer exists. Create the backup directly in the old web container, then continue with `docker stack rm adit_prod` as described above:

    ```bash
    docker exec --env DJANGO_SETTINGS_MODULE=adit.settings.production $(docker ps -q --filter label=com.docker.swarm.service.name=adit_prod_web | head -n1) ./manage.py dbbackup --clean -v 2
    ```

    If you set your own `STACK_NAME`, use it instead of `adit_prod`.

On the first start Compose warns that the volumes were "not created by Docker Compose"; this is expected. Swarm mode can stay on, it doesn't affect Compose. Only turn it off with `docker swarm leave --force` when no other Swarm stack runs on the server and no overlay network is needed anymore. If `docker network inspect -f '{{ .Driver }}' openradx-observability` shows `overlay`, the observability network still needs Swarm mode.

## User and Group Management

Administrators can create users by navigating to the Django Admin section. Alternatively, users can self-register, after which an administrator must approve and activate their account.

ADIT uses a group-based permission system:

- **Groups** define access to specific DICOM servers through source/destination permissions
- **Users** are assigned to one or more groups to inherit their permissions

### Creating and Managing Groups

1. **Access Django Admin**:
   - Log in as a staff user
   - Go to **Admin Section** → **Django Admin** (available at `/django-admin/` URL path)

2. **Create/Edit Groups**:
   - Navigate to **Authentication and Authorization** → **Groups**
   - Click "Add Group" or edit an existing group
   - Give the group a **Name** (e.g., "Radiologists", "Research Team")

3. **Assign Permissions**:
   - In the group form, you'll see **Available permissions** and **Chosen permissions**
   - Select the permissions you want from the available list:
     - `selective_transfer | selective transfer job | Can process urgently`
     - `selective_transfer | selective transfer job | Can transfer unpseudonymized`
     - `batch_transfer | batch transfer job | Can process urgently`
     - `batch_transfer | batch transfer job | Can transfer unpseudonymized`
     - `mass_transfer | mass transfer job | Can transfer unpseudonymized`
     - Plus other ADIT-specific permissions for viewing/adding jobs
   - Move them to **Chosen permissions**

4. **Add Users to Group**:
   - In the **Users** section, select users from **Available users**
   - Move them to **Chosen users**
   - Click **Save** to apply all changes

## Server and Folder Management

### Server Management

To add or configure DICOM servers, use the Django Admin interface:

1. Log in as an administrator
2. Go to **Admin Section** → **Django Admin** (available at `/django-admin/` URL path)
3. Navigate to **Core** → **Dicom servers**
4. Click **Add Dicom server**
5. Configure the server details:

   **Basic Settings:**
   - **Name**: Friendly name for the server
   - **Ae title**: DICOM Application Entity title
   - **Host**: Server hostname or IP address
   - **Port**: DICOM port number

   **DICOM Protocol Support:**
   - **Patient root find support**: Enable C-FIND at patient root level
   - **Patient root get support**: Enable C-GET at patient root level
   - **Patient root move support**: Enable C-MOVE at patient root level
   - **Study root find support**: Enable C-FIND at study root level
   - **Study root get support**: Enable C-GET at study root level
   - **Study root move support**: Enable C-MOVE at study root level
   - **Store scp support**: Enable C-STORE SCP operations
   - **Accepted calling ae titles** (default empty): The AE titles, separated by commas, that the server sends the images of a C-MOVE download from. ADIT receives C-MOVE images for every server on one receiver and assigns them to downloads by their StudyInstanceUID, so other senders can mix images into a download; with this set, images from other AE titles are skipped. This keeps out other PACS that send the same study, not a sender that uses an accepted AE title, as AE titles aren't authenticated (only access to the receiver's port restricts that). Leave it empty if unsure: some PACS (e.g. clusters) send from another AE title than they are queried with, and then the download would get no image
   - **Image level find support** (default on): Whether the server answers IMAGE-level queries completely. A C-MOVE download first lists the images of the study or series with them, to check that each one arrived and to request missing ones again one by one. Turn it off for a PACS that doesn't support these queries, caps their results (ADIT logs a warning when a C-MOVE sends more images than the list held) or is slow at them. Downloads then count the images of each series instead, as far as the PACS reports how many there are, and request a series with missing images again as a whole. When the PACS reports no counts at all, ADIT only checks that an image of each series arrived, and images it sends after its final C-MOVE response are lost

   **DICOMweb Settings (if applicable):**
   - **Dicomweb root url**: Base URL for DICOMweb services
   - **Dicomweb qido support**: Enable QIDO-RS (queries)
   - **Dicomweb wado support**: Enable WADO-RS (retrieval)
   - **Dicomweb stow support**: Enable STOW-RS (storage)
   - **Dicomweb qido prefix**: URL prefix for QIDO-RS endpoints
   - **Dicomweb wado prefix**: URL prefix for WADO-RS endpoints
   - **Dicomweb stow prefix**: URL prefix for STOW-RS endpoints
   - **Dicomweb authorization header**: Authentication header for DICOMweb requests

   **Query Settings:**
   - **Max search results**: Maximum number of C-FIND results per query (default 200). When a search hits this limit, ADIT splits the queried time range into smaller windows and searches again

6. **Configure Group Access**: In the **DICOM node group accesses** section, specify which groups can use this server as source or destination

!!! note "DICOM Protocol Support"
    To determine which DICOM protocols are supported by a server, consult the server's DICOM Conformance Statement.

### Folder Management

DICOM folders are destinations on a mounted network drive to which users can download data (instead of transferring it to a server). The folder paths must be located below the directory set in `MOUNT_DIR`, which is mounted as `/mnt` in the containers.

1. **Access Django Admin**: Navigate to **Admin Section** → **Django Admin**
2. **Configure Folders**: Go to **Core** → **Dicom folders**
3. **Add or Edit Folder**:
   - Click **Add dicom folder** to create a new folder configuration
   - Enter a **Name** for the folder (e.g., "Research Downloads")
   - Specify the **Path** where DICOM files should be stored
   - Set the **Quota**: The disk quota of this folder in GB
   - Set the **Warn size**: The used space in GB at which the admins are informed by email
4. **Assign to Groups**: In the **DICOM node group accesses** section, specify which groups can use this folder as destination (a folder is never a source)
5. **Save**: Click **Save** to apply changes

!!! tip "Quota Monitoring"
    Administrators receive an email when the used space of a folder reaches the configured warn size, allowing proactive storage management.

## Job Overview

The **Admin Section** (available at `/admin-section/` for staff users) includes a **Job Overview** table with one row per job type (Selective Transfer, Batch Query, Batch Transfer, Mass Transfer) and one column per status: Unverified, Pending, In Progress, Canceling, Canceled, Success, Warning, Failure. Each cell shows the number of jobs and links to the filtered job list of all users, where you can open individual jobs for details.

Below the Job Overview, the **API Usage** table lists per user the time of the last DICOMweb API request, the total response size and the total number of requests.

### Broadcasting Messages

Administrators can send an email to all users:

1. Navigate to **Admin Section** → **Send Email to all users** (available at `/admin-section/broadcast/`)
2. Enter a subject and the message and send it

## System Announcements

System administrators can inform users about important updates, maintenance schedules, or system changes through the announcement feature.

### Creating Announcements

1. **Access Admin Interface**: Navigate to **Admin Section** → **Django Admin** (available at `/django-admin/`)
2. **Find Project Settings**: Go to the "Common" section and select "Project settings"
3. **Edit Announcement**: In the Project Settings form, locate the "Announcement" field
4. **Enter Message**: Type your announcement message. HTML formatting is supported for rich text display
5. **Save Changes**: Click "Save" to publish the announcement

### Announcement Display

- Announcements appear prominently on the main/home page
- All logged-in users will see the announcement when they access ADIT

#### Example Announcements

**Maintenance Notice:**

```html
<strong>Scheduled Maintenance:</strong> ADIT will be offline for maintenance on
<strong>March 15, 2024 from 2:00 AM to 4:00 AM UTC</strong>. Please plan your
transfers accordingly.
```

## ADIT Client

The [ADIT Client](https://pypi.org/project/adit-client/) is a Python library that accesses the DICOMweb API of ADIT. It can query (QIDO-RS), retrieve (WADO-RS, including the NIfTI resources) and store (STOW-RS) DICOM data on the servers the user has access to. It cannot create or manage selective, batch or mass transfer jobs; those are only available in the web interface.

**Basic Usage:**

```python
from adit_client import AditClient

# Initialize client
client = AditClient(server_url="https://adit.example.com", auth_token="your-api-token")

# Search for studies. The first parameter is the AE title of the DICOM server
# to query, the second a dictionary of DICOM query keys.
studies = client.search_for_studies("ORTHANC1", {"PatientID": "12345"})

# Retrieve all images of a study as pydicom datasets,
# optionally pseudonymized on the fly.
images = client.retrieve_study("ORTHANC1", studies[0].StudyInstanceUID, pseudonym="XFE3TEW2N")

# Store the images on another DICOM server
client.store_images("ORTHANC2", images)
```

To create an API token for programmatic access:

1. **Navigate** to **Token Authentication** by going to **"Profile"** --> **"Manage API Tokens"**
2. **Description** & **Expiry Time** : Add a description (optional) and expiry time for the token.
3. **Click** on **"Generate Token"**.
4. This token will only be visible once, so make sure to copy it now and store it in a safe place. As you will not be able to see it again, you will have to generate a new token if you lose it.

### Revoking Tokens

- **Admins** can revoke tokens by navigating to **Django Admin** --> **Token Authentication**
