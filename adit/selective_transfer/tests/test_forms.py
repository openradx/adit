from typing import Any

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group

from adit.core.factories import DicomFolderFactory, DicomServerFactory
from adit.core.models import DicomNode
from adit.core.utils.auth_utils import grant_access
from adit.selective_transfer.forms import SelectiveTransferJobForm
from adit.selective_transfer.models import SelectiveTransferJob
from adit.selective_transfer.utils.testing_helpers import create_selective_transfer_group


def _make_form(destination: DicomNode, **data: Any) -> SelectiveTransferJobForm:
    user = UserFactory.create()
    group = create_selective_transfer_group()
    add_user_to_group(user, group)
    source = DicomServerFactory.create()
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)
    return SelectiveTransferJobForm(
        {"source": source.pk, "destination": destination.pk, **data},
        user=user,
        advanced_options_collapsed=False,
    )


@pytest.mark.django_db
def test_archive_and_nifti_options_of_a_folder():
    form = _make_form(
        DicomFolderFactory.create(),
        archive_password="mysecret",
        archive_format="7z",
        convert_to_nifti=True,
    )

    assert form.is_valid(), form.errors
    job = form.save(commit=False)
    assert job.archive_password == "mysecret"
    assert job.archive_format == SelectiveTransferJob.ArchiveFormat.SEVEN_ZIP
    assert job.convert_to_nifti is True


@pytest.mark.django_db
def test_archive_and_nifti_options_are_ignored_for_a_server():
    form = _make_form(
        DicomServerFactory.create(), archive_password="mysecret", convert_to_nifti=True
    )

    assert form.is_valid(), form.errors
    job = form.save(commit=False)
    assert job.archive_password == ""
    assert job.convert_to_nifti is False


@pytest.mark.django_db
@pytest.mark.parametrize("data", [{}, {"archive_format": ""}])
def test_archive_format_defaults_to_zip(data: dict[str, str]):
    form = _make_form(DicomFolderFactory.create(), **data)

    assert form.is_valid(), form.errors
    assert form.save(commit=False).archive_format == SelectiveTransferJob.ArchiveFormat.ZIP


@pytest.mark.django_db
def test_unknown_archive_format_is_rejected():
    form = _make_form(DicomFolderFactory.create(), archive_format="rar")

    assert not form.is_valid()
    assert "archive_format" in form.errors
