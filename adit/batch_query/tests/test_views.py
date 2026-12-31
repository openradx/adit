import pandas as pd
import pytest
from adit_radis_shared.accounts.factories import UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from pytest_django.asserts import assertContains

from adit.core.factories import DicomServerFactory
from adit.core.models import DicomJob, DicomTask
from adit.core.utils.auth_utils import grant_access
from adit.core.utils.testing_helpers import create_excel_file

from ..factories import BatchQueryJobFactory, BatchQueryResultFactory, BatchQueryTaskFactory
from ..models import BatchQueryJob
from ..utils.testing_helpers import create_batch_query_group


@pytest.mark.django_db
def test_batch_query_job_list_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.get("/batch-query/jobs/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_batch_query_job_create_view(client: Client):
    user = UserFactory.create(is_active=True)
    permission = Permission.objects.get(
        codename="add_batchqueryjob",
        content_type=ContentType.objects.get(app_label="batch_query", model="batchqueryjob"),
    )
    user.user_permissions.add(permission)
    client.force_login(user)

    response = client.get("/batch-query/jobs/new/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_batch_query_job_create_view_shows_batch_file_errors(client: Client):
    user = UserFactory.create()
    group = create_batch_query_group()
    add_user_to_group(user, group)
    source = DicomServerFactory.create()
    grant_access(group, source, source=True)
    client.force_login(user)

    df = pd.DataFrame([["001", "no date"]], columns=["PatientID", "From"])
    payload = create_excel_file(df, "batch_query.xlsx")
    batch_file = SimpleUploadedFile(payload["name"], payload["buffer"], payload["mimeType"])

    response = client.post(
        reverse("batch_query_job_create"),
        {
            "source": source.pk,
            "project_name": "Apollo project",
            "project_description": "Fly to the moon",
            "batch_file": batch_file,
        },
    )

    assert list(response.context["form"].errors) == ["batch_file"]
    assertContains(response, "Invalid batch file.")
    assertContains(response, "<pre>Invalid data on line 2:\nFrom - Date has wrong format.\n</pre>")
    assert not BatchQueryJob.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("patient_id,has_warning", [(1001, True), ("1001", False)])
def test_batch_query_job_create_view_warns_about_ids_stored_as_numbers(
    client: Client, patient_id: int | str, has_warning: bool
):
    user = UserFactory.create()
    group = create_batch_query_group()
    add_user_to_group(user, group)
    source = DicomServerFactory.create()
    grant_access(group, source, source=True)
    client.force_login(user)

    df = pd.DataFrame([[patient_id, "CT"]], columns=["PatientID", "Modality"])
    payload = create_excel_file(df, "batch_query.xlsx")
    batch_file = SimpleUploadedFile(payload["name"], payload["buffer"], payload["mimeType"])

    response = client.post(
        reverse("batch_query_job_create"),
        {
            "source": source.pk,
            "project_name": "Apollo project",
            "project_description": "Fly to the moon",
            "batch_file": batch_file,
        },
        follow=True,
    )

    assert BatchQueryJob.objects.count() == 1
    messages = [str(message) for message in response.context["messages"]]
    assert len(messages) == int(has_warning)
    if has_warning:
        assert "PatientID on line 2" in messages[0]


@pytest.mark.django_db
def test_batch_query_job_detail_view(client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    client.force_login(user)

    response = client.get(f"/batch-query/jobs/{job.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    "path,params",
    [
        ("/batch-query/jobs/", {"status": "XX"}),
        ("/batch-query/jobs/{pk}/", {"status": "XX"}),
        ("/batch-query/jobs/{pk}/results/", {"task_id": "abc"}),
    ],
)
def test_batch_query_lists_show_everything_with_an_invalid_filter(
    client: Client, path: str, params: dict[str, str]
):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    BatchQueryResultFactory.create(job=job, query=BatchQueryTaskFactory.create(job=job))
    client.force_login(user)

    response = client.get(path.format(pk=job.pk), params)

    assert len(response.context["table"].rows) == 1
    assertContains(response, "Invalid filter, reset to default.")


@pytest.mark.django_db
def test_batch_query_job_verify_view(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    job = BatchQueryJobFactory.create(owner=user, status=DicomJob.Status.UNVERIFIED)
    client.force_login(user)

    response = client.post(f"/batch-query/jobs/{job.pk}/verify/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_job_cancel_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user, status=DicomJob.Status.PENDING)
    client.force_login(user)

    response = client.post(f"/batch-query/jobs/{job.pk}/cancel/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_job_resume_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user, status=DicomJob.Status.CANCELED)
    client.force_login(user)

    response = client.post(f"/batch-query/jobs/{job.pk}/resume/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_job_retry_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user, status=DicomJob.Status.FAILURE)
    client.force_login(user)

    response = client.post(f"/batch-query/jobs/{job.pk}/retry/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_job_restart_view(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    job = BatchQueryJobFactory.create(owner=user, status=DicomJob.Status.FAILURE)
    client.force_login(user)

    response = client.post(f"/batch-query/jobs/{job.pk}/restart/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_job_delete_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user, status=DicomJob.Status.PENDING)
    client.force_login(user)

    response = client.post(f"/batch-query/jobs/{job.pk}/delete/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_result_list_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    client.force_login(user)

    response = client.get(f"/batch-query/jobs/{job.pk}/results/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_batch_query_result_download_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    client.force_login(user)

    response = client.get(f"/batch-query/jobs/{job.pk}/download/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_batch_query_task_detail_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    task = BatchQueryTaskFactory.create(job=job)
    client.force_login(user)

    response = client.get(f"/batch-query/tasks/{task.pk}/")
    assert response.status_code == 200


@pytest.mark.django_db
def test_batch_query_task_delete_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    task_to_delete = BatchQueryTaskFactory.create(job=job, status=DicomTask.Status.PENDING)

    client.force_login(user)

    response = client.post(f"/batch-query/tasks/{task_to_delete.pk}/delete/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_task_kill_view(client: Client):
    user = UserFactory.create(is_active=True, is_staff=True)
    job = BatchQueryJobFactory.create(owner=user)
    task = BatchQueryTaskFactory.create(job=job, status=DicomTask.Status.IN_PROGRESS)
    client.force_login(user)

    response = client.post(f"/batch-query/tasks/{task.pk}/kill/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_task_reset_view(client: Client):
    user = UserFactory.create(is_active=True)
    job = BatchQueryJobFactory.create(owner=user)
    task = BatchQueryTaskFactory.create(job=job, status=DicomTask.Status.FAILURE)
    client.force_login(user)

    response = client.post(f"/batch-query/tasks/{task.pk}/reset/")
    assert response.status_code == 302


@pytest.mark.django_db
def test_batch_query_help_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.get("/batch-query/help/", HTTP_HX_REQUEST="true")
    assert response.status_code == 200


@pytest.mark.django_db
def test_batch_query_update_preferences_view(client: Client):
    user = UserFactory.create(is_active=True)
    client.force_login(user)

    response = client.post(
        "/batch-query/update-preferences/",
        data={"batch_query_urgent": "true"},
        HTTP_HX_REQUEST="true",
    )

    assert response.status_code == 200
