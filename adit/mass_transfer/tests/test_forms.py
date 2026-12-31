import json

import pytest
from adit_radis_shared.accounts.factories import GroupFactory, UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_permission, add_user_to_group

from adit.core.factories import DicomFolderFactory, DicomServerFactory
from adit.core.utils.auth_utils import grant_access

from ..factories import MassTransferJobFactory
from ..forms import MassTransferJobForm
from ..models import MassTransferJob


@pytest.fixture
def form_env():
    """Create a user, source server, destination folder, and grant access."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)
    return {"user": user, "source": source, "destination": destination}


def _make_form(form_env, **overrides):
    """Build a MassTransferJobForm with sensible defaults, applying overrides."""
    data = {
        "source": form_env["source"].pk,
        "destination": form_env["destination"].pk,
        "start_date": "2024-01-01",
        "end_date": "2024-01-03",
        "partition_granularity": "daily",
        "pseudonymize": True,
        "pseudonym_salt": "",
        "filters_json": json.dumps([{"modality": "CT"}]),
    }
    data.update(overrides)
    return MassTransferJobForm(data=data, user=form_env["user"])


# --- same_pseudonyms_as ---


@pytest.mark.django_db
def test_same_pseudonyms_as_offers_only_own_jobs_with_salt(form_env):
    user = form_env["user"]
    older = MassTransferJobFactory.create(owner=user, pseudonym_salt="older-salt")
    newer = MassTransferJobFactory.create(owner=user, pseudonym_salt="newer-salt")
    MassTransferJobFactory.create(owner=user, pseudonym_salt="")
    MassTransferJobFactory.create(owner=user, pseudonymize=False, pseudonym_salt="")
    MassTransferJobFactory.create(pseudonym_salt="foreign-salt")

    form = MassTransferJobForm(user=user)

    assert list(form.fields["same_pseudonyms_as"].queryset) == [newer, older]  # type: ignore[attr-defined]


@pytest.mark.django_db
def test_same_pseudonyms_as_takes_over_the_salt(form_env):
    previous = MassTransferJobFactory.create(owner=form_env["user"], pseudonym_salt="old-salt")

    form = _make_form(form_env, same_pseudonyms_as=previous.pk, pseudonym_salt="pre-filled")

    assert form.is_valid(), form.errors
    assert form.save(commit=False).pseudonym_salt == "old-salt"


@pytest.mark.django_db
def test_without_same_pseudonyms_as_the_entered_salt_is_used(form_env):
    MassTransferJobFactory.create(owner=form_env["user"], pseudonym_salt="old-salt")

    form = _make_form(form_env, same_pseudonyms_as="", pseudonym_salt="pre-filled")

    assert form.is_valid(), form.errors
    assert form.save(commit=False).pseudonym_salt == "pre-filled"


@pytest.mark.django_db
@pytest.mark.parametrize("is_staff", [False, True])
def test_same_pseudonyms_as_rejects_a_foreign_job(form_env, is_staff: bool):
    form_env["user"].is_staff = is_staff
    foreign = MassTransferJobFactory.create(pseudonym_salt="foreign-salt")

    form = _make_form(form_env, same_pseudonyms_as=foreign.pk)

    assert not form.is_valid()
    assert "same_pseudonyms_as" in form.errors
    assert "foreign-salt" not in form.as_p()


@pytest.mark.django_db
def test_same_pseudonyms_as_is_ignored_when_not_pseudonymizing(form_env):
    add_permission(form_env["user"], MassTransferJob, "can_transfer_unpseudonymized")
    previous = MassTransferJobFactory.create(owner=form_env["user"], pseudonym_salt="old-salt")

    form = _make_form(form_env, pseudonymize=False, same_pseudonyms_as=previous.pk)

    assert form.is_valid(), form.errors
    assert form.save(commit=False).pseudonym_salt == ""


# --- can_transfer_unpseudonymized ---


@pytest.mark.django_db
def test_pseudonymize_disabled_without_unpseudonymized_permission(form_env):
    form = MassTransferJobForm(user=form_env["user"])

    assert form.fields["pseudonymize"].disabled is True
    assert form["pseudonymize"].value() is True


@pytest.mark.django_db
def test_pseudonymize_enabled_with_unpseudonymized_permission(form_env):
    add_permission(form_env["user"], MassTransferJob, "can_transfer_unpseudonymized")

    form = MassTransferJobForm(user=form_env["user"])

    assert form.fields["pseudonymize"].disabled is False


@pytest.mark.django_db
def test_unpseudonymized_post_without_permission_stays_pseudonymized(form_env):
    """A crafted POST cannot switch pseudonymization off: the disabled field
    ignores the submitted value."""
    form = _make_form(form_env, pseudonymize=False, pseudonym_salt="my-salt")

    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonymize"] is True
    assert form.cleaned_data["pseudonym_salt"] == "my-salt"
    job = form.save(commit=False)
    assert job.pseudonymize is True


@pytest.mark.django_db
def test_unpseudonymized_post_without_permission_and_unticked_initial_is_rejected(form_env):
    form = MassTransferJobForm(
        data={
            "source": form_env["source"].pk,
            "destination": form_env["destination"].pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonym_salt": "",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        initial={"pseudonymize": False},
        user=form_env["user"],
    )

    assert not form.is_valid()
    assert form.errors["pseudonymize"] == ["You are only allowed to transfer pseudonymized."]


@pytest.mark.django_db
def test_unpseudonymized_post_with_permission_is_accepted(form_env):
    add_permission(form_env["user"], MassTransferJob, "can_transfer_unpseudonymized")

    form = _make_form(form_env, pseudonymize=False, pseudonym_salt="my-salt")

    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonymize"] is False
    assert form.cleaned_data["pseudonym_salt"] == ""
    job = form.save(commit=False)
    assert job.pseudonymize is False


@pytest.mark.django_db
def test_clean_clears_salt_when_pseudonymize_unchecked():
    """When pseudonymize is unchecked, the salt should be cleared."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    add_permission(group, MassTransferJob, "can_transfer_unpseudonymized")
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": False,
            "pseudonym_salt": "should-be-cleared",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonym_salt"] == ""


@pytest.mark.django_db
def test_clean_keeps_salt_when_pseudonymize_checked():
    """When pseudonymize is checked, the salt should be preserved."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "my-custom-salt",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonym_salt"] == "my-custom-salt"


@pytest.mark.django_db
def test_clean_allows_empty_salt_with_pseudonymize_for_random_mode():
    """Pseudonymize checked with empty salt = random pseudonyms (no linking)."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonym_salt"] == ""
    assert form.cleaned_data["pseudonymize"] is True


@pytest.mark.django_db
def test_clean_destination_accepts_server():
    """Server destinations should be accepted."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomServerFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_clean_destination_accepts_folder():
    """Folder destinations should still be accepted (regression guard)."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_clean_clears_nifti_with_server_destination():
    """NIfTI conversion should be silently cleared when destination is a server."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomServerFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "convert_to_nifti": True,
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["convert_to_nifti"] is False


@pytest.mark.django_db
def test_clean_allows_nifti_with_folder_destination():
    """NIfTI conversion should be allowed when destination is a folder."""
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "convert_to_nifti": True,
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert form.is_valid(), form.errors
    assert form.cleaned_data["convert_to_nifti"] is True


# --- clean_filters_json tests ---


@pytest.mark.django_db
def test_clean_filters_json_invalid_json(form_env):
    form = _make_form(form_env, filters_json="{not valid json")
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_non_array(form_env):
    form = _make_form(form_env, filters_json=json.dumps({"modality": "CT"}))
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_empty_array(form_env):
    form = _make_form(form_env, filters_json=json.dumps([]))
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_non_dict_item(form_env):
    form = _make_form(form_env, filters_json=json.dumps(["not a dict"]))
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_negative_age(form_env):
    form = _make_form(form_env, filters_json=json.dumps([{"min_age": -5}]))
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_inverted_age_range(form_env):
    form = _make_form(form_env, filters_json=json.dumps([{"min_age": 90, "max_age": 18}]))
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_extra_fields(form_env):
    form = _make_form(form_env, filters_json=json.dumps([{"modality": "CT", "unknown_field": "x"}]))
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_exclude_filter_accepted(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps(
            [
                {"modality": "CT"},
                {"mode": "exclude", "series_description": "Localizer"},
            ]
        ),
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_clean_filters_json_rejects_all_exclude(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps([{"mode": "exclude", "series_description": "Localizer"}]),
    )
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_rejects_empty_exclude(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps([{"modality": "CT"}, {"mode": "exclude"}]),
    )
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_rejects_unknown_mode(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps([{"mode": "maybe", "modality": "CT"}]),
    )
    assert not form.is_valid()
    assert "filters_json" in form.errors


# --- clean / clean_source validation tests ---


@pytest.mark.django_db
def test_clean_rejects_end_date_before_start_date(form_env):
    form = _make_form(form_env, start_date="2024-06-01", end_date="2024-01-01")
    assert not form.is_valid()
    assert "__all__" in form.errors


@pytest.mark.django_db
def test_clean_source_rejects_folder():
    user = UserFactory.create()
    source_folder = DicomFolderFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    grant_access(group, source_folder, source=True)
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source_folder.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert not form.is_valid()
    assert "source" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_min_instances_valid(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps([{"modality": "CT", "min_number_of_series_related_instances": 5}]),
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_clean_filters_json_min_instances_zero_rejected(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps([{"modality": "CT", "min_number_of_series_related_instances": 0}]),
    )
    assert not form.is_valid()
    assert "filters_json" in form.errors


@pytest.mark.django_db
def test_clean_filters_json_min_instances_null_accepted(form_env):
    form = _make_form(
        form_env,
        filters_json=json.dumps(
            [{"modality": "CT", "min_number_of_series_related_instances": None}]
        ),
    )
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_clean_filters_json_min_instances_omitted_accepted(form_env):
    form = _make_form(form_env, filters_json=json.dumps([{"modality": "CT"}]))
    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_clean_source_rejects_unauthorized_server():
    user = UserFactory.create()
    source = DicomServerFactory.create()
    destination = DicomFolderFactory.create()
    group = GroupFactory.create()
    add_user_to_group(user, group)
    # Only grant destination access, not source
    grant_access(group, destination, destination=True)

    form = MassTransferJobForm(
        data={
            "source": source.pk,
            "destination": destination.pk,
            "start_date": "2024-01-01",
            "end_date": "2024-01-03",
            "partition_granularity": "daily",
            "pseudonymize": True,
            "pseudonym_salt": "",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert not form.is_valid()
    assert "source" in form.errors
