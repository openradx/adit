"""Tests the pages with the forms, which lay out their fields in the template."""

import re

import pandas as pd
import pytest
from adit_radis_shared.accounts.factories import UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_permission, add_user_to_group
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse

from adit.batch_query.utils.testing_helpers import create_batch_query_group
from adit.batch_transfer.utils.testing_helpers import create_batch_transfer_group
from adit.core.utils.testing_helpers import create_excel_file
from adit.mass_transfer.utils.testing_helpers import create_mass_transfer_group
from adit.selective_transfer.utils.testing_helpers import create_selective_transfer_group
from adit.upload.utils.testing_helpers import create_upload_group

JOB_FORMS = [
    ("batch_query_job_create", create_batch_query_group),
    ("batch_transfer_job_create", create_batch_transfer_group),
    ("mass_transfer_job_create", create_mass_transfer_group),
    ("selective_transfer_job_create", create_selective_transfer_group),
    ("upload_create", create_upload_group),
]


def login(client: Client, group: Group) -> None:
    user = UserFactory.create()
    add_user_to_group(user, group)
    client.force_login(user)


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,create_group", JOB_FORMS)
def test_page_shows_every_field_of_its_form(client: Client, url_name: str, create_group):
    group = create_group()
    app_label = url_name.removesuffix("_job_create")
    if url_name.startswith(("batch", "selective")):
        add_permission(group, app_label, "can_process_urgently")
    login(client, group)

    response = client.get(reverse(url_name))

    shown = re.findall(r'<(?:input|select|textarea)[^>]* name="(\w+)"', response.content.decode())
    missing = set(response.context["form"].fields) - set(shown)
    if url_name == "mass_transfer_job_create":
        # The page does not offer these two fields
        missing -= {"trial_protocol_id", "trial_protocol_name"}
    assert not missing
    assert "csrfmiddlewaretoken" in shown


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,create_group", JOB_FORMS[:2] + JOB_FORMS[3:4])
def test_page_hides_urgent_without_the_permission(client: Client, url_name: str, create_group):
    login(client, create_group())

    response = client.get(reverse(url_name))

    assert response.status_code == 200
    assert 'name="urgent"' not in response.content.decode()


@pytest.mark.django_db
@pytest.mark.parametrize("url_name,create_group", JOB_FORMS[:2])
def test_page_links_to_the_errors_in_the_rows_of_the_batch_file(
    client: Client, url_name: str, create_group
):
    login(client, create_group())
    link = 'data-bs-target="#batch_file_errors_modal"'
    file = create_excel_file(pd.DataFrame([["1001"]], columns=["PatientID"]), "batch_file.xlsx")

    html = client.get(reverse(url_name)).content.decode()
    assert 'enctype="multipart/form-data"' in html
    assert link not in html

    response = client.post(
        reverse(url_name), {"batch_file": SimpleUploadedFile(file["name"], file["buffer"])}
    )
    assert response.context["form"].errors["batch_file"] == ["Invalid batch file."]
    assert response.content.decode().count(link) == 1

    response = client.post(
        reverse(url_name), {"batch_file": SimpleUploadedFile("batch_file.xlsx", b"no Excel file")}
    )
    assert response.context["form"].errors["batch_file"] == ["Invalid Excel (.xlsx) file."]
    assert link not in response.content.decode()


@pytest.mark.django_db
def test_mass_transfer_page_starts_the_filters_editor(client: Client):
    login(client, create_mass_transfer_group())

    html = client.get(reverse("mass_transfer_job_create")).content.decode()

    start = html.index("CodeMirror.fromTextArea(")
    assert html.index("codemirror.min.js") < start
    assert "&quot;mode&quot;: &quot;include&quot;" in html[:start]
