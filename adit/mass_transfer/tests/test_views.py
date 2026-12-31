"""Behavioural HTTP tests for the mass_transfer views.

These go beyond "page loads / status == 200" and assert real outcomes:
permission gating (403), owner-scoped querysets (404 for foreign jobs),
staff-vs-owner Excel-export scoping, and DB side effects of a create POST.
"""

import io
import json
from datetime import UTC, datetime

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_permission, add_user_to_group
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from openpyxl import Workbook, load_workbook
from pytest_django.asserts import assertContains
from pytest_mock import MockerFixture

from adit.core.factories import DicomFolderFactory, DicomServerFactory
from adit.core.models import DicomJob
from adit.core.utils.auth_utils import grant_access

from ..factories import MassTransferJobFactory, MassTransferTaskFactory
from ..models import (
    MassTransferJob,
    MassTransferSettings,
    MassTransferTask,
    MassTransferVolume,
)


@pytest.fixture
def settings_no_toolbar(settings):
    """Disable the debug toolbar so HTML views don't blow up with the known
    `NoReverseMatch: 'djdt'` quirk under the development settings module."""
    settings.DEBUG = False
    settings.DEBUG_TOOLBAR_CONFIG = {"SHOW_TOOLBAR_CALLBACK": lambda request: False}
    return settings


def _make_volume(job: MassTransferJob, **overrides) -> MassTransferVolume:
    defaults = dict(
        job=job,
        partition_key="2024-01-01",
        study_instance_uid="1.2.3",
        series_instance_uid="1.2.3.4",
        study_datetime="2024-01-01T00:00:00Z",
    )
    defaults.update(overrides)
    return MassTransferVolume.objects.create(**defaults)


# --- Permission gating on the create view -----------------------------------


@pytest.mark.django_db
def test_create_view_forbidden_without_permission(client: Client, settings_no_toolbar):
    """A logged-in user lacking `add_masstransferjob` is denied (403)."""
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.get(reverse("mass_transfer_job_create"))

    assert response.status_code == 403


@pytest.mark.django_db
def test_create_view_allowed_with_permission(client: Client, settings_no_toolbar):
    """With the permission granted the create form renders."""
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    add_user_to_group(user, group)
    add_permission(user, "mass_transfer", "add_masstransferjob")
    client.force_login(user)

    response = client.get(reverse("mass_transfer_job_create"))

    assert response.status_code == 200


# --- Owner-scoped detail view -----------------------------------------------


@pytest.mark.django_db
def test_detail_view_owner_can_see_own_job(client: Client, settings_no_toolbar):
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    client.force_login(owner)

    response = client.get(reverse("mass_transfer_job_detail", args=[job.pk]))

    assert response.status_code == 200
    assert response.context["job"].pk == job.pk


@pytest.mark.django_db
def test_detail_view_foreign_job_is_not_found(client: Client, settings_no_toolbar):
    """A non-staff user must NOT see another user's job: owner-scoped queryset
    turns the foreign pk into a 404 (not a 200, not a 403)."""
    owner = UserFactory.create(is_active=True)
    other = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    client.force_login(other)

    response = client.get(reverse("mass_transfer_job_detail", args=[job.pk]))

    assert response.status_code == 404


@pytest.mark.django_db
def test_detail_view_staff_can_see_foreign_job(client: Client, settings_no_toolbar):
    """Staff bypass owner scoping and may view any job."""
    owner = UserFactory.create(is_active=True)
    staff = UserFactory.create(is_active=True, is_staff=True)
    job = MassTransferJobFactory.create(owner=owner)
    client.force_login(staff)

    response = client.get(reverse("mass_transfer_job_detail", args=[job.pk]))

    assert response.status_code == 200
    assert response.context["job"].pk == job.pk


# --- Excel export ------------------------------------------------------------


def _export(client: Client, job: MassTransferJob) -> Workbook:
    response = client.get(reverse("mass_transfer_job_excel_export", args=[job.pk]))
    assert response.status_code == 200
    return load_workbook(io.BytesIO(response.content))


def _read_volumes(workbook: Workbook) -> list[dict]:
    header, *rows = workbook["Volumes"].iter_rows()
    names = [cell.value for cell in header]
    return [dict(zip(names, row, strict=True)) for row in rows]


@pytest.mark.django_db
def test_excel_export_owner_gets_own_volumes(client: Client):
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner, pseudonym_salt="0012345")
    _make_volume(job, patient_id="PID-1", series_instance_uid="9.9.9.1")
    _make_volume(job, patient_id="PID-2", series_instance_uid="9.9.9.2")
    _make_volume(MassTransferJobFactory.create(owner=owner), patient_id="PID-3")
    client.force_login(owner)

    response = client.get(reverse("mass_transfer_job_excel_export", args=[job.pk]))
    workbook = load_workbook(io.BytesIO(response.content))

    assert response["Content-Type"].endswith("spreadsheetml.sheet")
    assert f'filename="mass_transfer_job_{job.pk}.xlsx"' in response["Content-Disposition"]
    assert [volume["patient_id"].value for volume in _read_volumes(workbook)] == ["PID-1", "PID-2"]
    assert workbook.sheetnames == ["Volumes", "Pseudonym salt"]
    assert [cell.value for cell in workbook["Pseudonym salt"]["A"]] == ["pseudonym_salt", "0012345"]


@pytest.mark.django_db
def test_excel_export_foreign_job_is_not_found_for_owner(client: Client):
    """A non-staff user cannot export another user's job (owner-scoped → 404)."""
    owner = UserFactory.create(is_active=True)
    other = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    _make_volume(job, patient_id="SECRET")
    client.force_login(other)

    response = client.get(reverse("mass_transfer_job_excel_export", args=[job.pk]))

    assert response.status_code == 404


@pytest.mark.django_db
def test_excel_export_staff_can_export_foreign_job(client: Client):
    """Staff scoping covers all jobs: a staff user can export a job they don't own."""
    owner = UserFactory.create(is_active=True)
    staff = UserFactory.create(is_active=True, is_staff=True)
    job = MassTransferJobFactory.create(owner=owner)
    _make_volume(job, patient_id="PID-STAFF", series_instance_uid="7.7.7.1")
    client.force_login(staff)

    assert _read_volumes(_export(client, job))[0]["patient_id"].value == "PID-STAFF"


@pytest.mark.django_db
def test_excel_export_is_locked_for_non_staff(client: Client, settings_no_toolbar):
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    _make_volume(job, patient_id="SECRET")
    MassTransferSettings.objects.update_or_create(defaults={"locked": True})
    client.force_login(owner)

    response = client.get(reverse("mass_transfer_job_excel_export", args=[job.pk]))

    assert "spreadsheet" not in response["Content-Type"]


@pytest.mark.django_db
def test_excel_export_without_salt_has_no_salt_sheet(client: Client):
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner, pseudonymize=False, pseudonym_salt="")
    _make_volume(job)
    client.force_login(owner)

    assert _export(client, job).sheetnames == ["Volumes"]


@pytest.mark.django_db
def test_excel_export_keeps_text_numbers_and_dates(client: Client, settings):
    settings.TIME_ZONE = "Europe/Berlin"
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    texts = {
        "patient_id": "0012345",
        "accession_number": "-1",
        "study_description": "=1+1",
        "series_description": "CT Thorax\n=1+1",
        "institution_name": " @SUM(1)",
    }
    _make_volume(
        job,
        **texts,
        series_number=-5,
        number_of_images=300,
        study_datetime=datetime(2024, 6, 30, 22, 30, tzinfo=UTC),
    )
    client.force_login(owner)

    (volume,) = _read_volumes(_export(client, job))

    for column, text in texts.items():
        assert (volume[column].data_type, volume[column].value) == ("s", text), column
    assert volume["pseudonym"].value is None
    assert volume["series_number"].value == -5
    assert volume["number_of_images"].value == 300
    assert volume["study_datetime"].is_date
    assert volume["study_datetime"].value == datetime(2024, 7, 1, 0, 30)


@pytest.mark.django_db
def test_excel_export_with_too_many_volumes_shows_error(client: Client, mocker: MockerFixture):
    mocker.patch("adit.mass_transfer.views.MAX_ROWS", 2)
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    _make_volume(job, series_instance_uid="1")
    _make_volume(job, series_instance_uid="2")
    client.force_login(owner)

    response = client.get(reverse("mass_transfer_job_excel_export", args=[job.pk]))

    assert response.status_code == 302
    assert response["Location"] == job.get_absolute_url()
    (message,) = get_messages(response.wsgi_request)
    assert "can't be exported" in str(message)


# --- Create POST writes the expected DB objects -----------------------------


@pytest.mark.django_db(transaction=True)
def test_create_post_creates_job_and_tasks(client: Client, settings_no_toolbar):
    """A valid POST to the create view must persist a MassTransferJob owned by
    the requester plus the partitioned MassTransferTasks, and (since
    START_MASS_TRANSFER_UNVERIFIED is True) move the job to PENDING.

    transaction=True is required so the Procrastinate queueing job that
    form_valid defers is actually committed/visible.
    """
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    add_user_to_group(user, group)
    add_permission(user, "mass_transfer", "add_masstransferjob")

    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    client.force_login(user)

    assert MassTransferJob.objects.count() == 0

    response = client.post(
        reverse("mass_transfer_job_create"),
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonyms": "salt",
            "pseudonym_salt": "my-salt",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
    )

    # CreateView redirects to the new job's absolute url on success.
    assert response.status_code == 302, getattr(response, "context", None)

    job = MassTransferJob.objects.get()
    assert job.owner == user
    # Daily partitions across a 3-day inclusive window -> 3 tasks.
    tasks = MassTransferTask.objects.filter(job=job)
    assert tasks.count() == 3
    assert {t.source_id for t in tasks} == {source.pk}
    assert {t.destination_id for t in tasks} == {destination.pk}
    assert job.pseudonymize is True
    assert job.pseudonym_salt == "my-salt"
    # START_MASS_TRANSFER_UNVERIFIED is True -> job is verified/queued.
    assert job.status == DicomJob.Status.PENDING


def _setup_creator(*, can_transfer_unpseudonymized: bool):
    user = UserFactory.create(is_active=True)
    group = GroupFactory.create()
    add_user_to_group(user, group)
    add_permission(user, "mass_transfer", "add_masstransferjob")
    if can_transfer_unpseudonymized:
        add_permission(user, "mass_transfer", "can_transfer_unpseudonymized")

    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)
    return user, source, destination


def _post_unticked_pseudonymize(client: Client, source, destination):
    # A browser leaves an unticked checkbox out of the POST data.
    return client.post(
        reverse("mass_transfer_job_create"),
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonyms": "salt",
            "pseudonym_salt": "my-salt",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
    )


@pytest.mark.django_db(transaction=True)
def test_create_post_unpseudonymized_without_permission_creates_pseudonymized_job(
    client: Client, settings_no_toolbar
):
    """Without `can_transfer_unpseudonymized` an unticked Pseudonymize checkbox
    must not lead to an unpseudonymized job."""
    user, source, destination = _setup_creator(can_transfer_unpseudonymized=False)
    client.force_login(user)

    response = _post_unticked_pseudonymize(client, source, destination)

    assert response.status_code == 302, getattr(response, "context", None)
    assert not MassTransferJob.objects.filter(pseudonymize=False).exists()
    job = MassTransferJob.objects.get()
    assert job.pseudonymize is True
    assert job.pseudonym_salt == "my-salt"


@pytest.mark.django_db(transaction=True)
def test_create_post_unpseudonymized_with_permission_creates_unpseudonymized_job(
    client: Client, settings_no_toolbar
):
    user, source, destination = _setup_creator(can_transfer_unpseudonymized=True)
    client.force_login(user)

    response = _post_unticked_pseudonymize(client, source, destination)

    assert response.status_code == 302, getattr(response, "context", None)
    job = MassTransferJob.objects.get()
    assert job.pseudonymize is False
    assert job.pseudonym_salt == ""
    assert job.status == DicomJob.Status.PENDING


@pytest.mark.django_db
def test_create_post_without_permission_creates_nothing(client: Client, settings_no_toolbar):
    """Posting without the add permission is forbidden and writes no rows."""
    user = UserFactory.create(is_active=True)
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    client.force_login(user)

    response = client.post(
        reverse("mass_transfer_job_create"),
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": False,
            "pseudonyms": "new",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
    )

    assert response.status_code == 403
    assert MassTransferJob.objects.count() == 0


# --- Detail/CSV require authentication --------------------------------------


@pytest.mark.django_db
def test_detail_view_anonymous_redirected_to_login(client: Client, settings_no_toolbar):
    job = MassTransferJobFactory.create()

    response = client.get(reverse("mass_transfer_job_detail", args=[job.pk]))

    # LoginRequiredMixin redirects unauthenticated users to the login page.
    assert response.status_code == 302
    assert "/accounts/login" in response["Location"]


# --- Task detail owner scoping ----------------------------------------------


@pytest.mark.django_db
def test_task_detail_shows_all_volumes_with_an_invalid_filter(client: Client, settings_no_toolbar):
    owner = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    task = MassTransferTaskFactory.create(job=job)
    _make_volume(job, task=task)
    client.force_login(owner)

    response = client.get(
        reverse("mass_transfer_task_detail", args=[task.pk]), {"status": "invalid"}
    )

    assert len(response.context["table"].rows) == 1
    assertContains(response, "Invalid filter, reset to default.")


@pytest.mark.django_db
def test_task_detail_foreign_task_is_not_found(client: Client, settings_no_toolbar):
    owner = UserFactory.create(is_active=True)
    other = UserFactory.create(is_active=True)
    job = MassTransferJobFactory.create(owner=owner)
    task = MassTransferTaskFactory.create(job=job)
    client.force_login(other)

    response = client.get(reverse("mass_transfer_task_detail", args=[task.pk]))

    assert response.status_code == 404
