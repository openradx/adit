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
        "pseudonyms": "new",
        "filters_json": json.dumps([{"modality": "CT"}]),
    }
    data.update(overrides)
    return MassTransferJobForm(data=data, user=form_env["user"])


# --- pseudonyms ---


@pytest.mark.django_db
def test_new_pseudonyms_are_the_default_and_get_a_new_salt(form_env):
    assert MassTransferJobForm(user=form_env["user"])["pseudonyms"].value() == "new"

    salts = set()
    for _ in range(2):
        form = _make_form(form_env, pseudonyms="new", pseudonym_salt="ignored")
        assert form.is_valid(), form.errors
        salts.add(form.save(commit=False).pseudonym_salt)

    assert len(salts) == 2
    assert all(len(salt) == 64 for salt in salts)


@pytest.mark.django_db
def test_only_own_jobs_with_salt_are_offered(form_env):
    user = form_env["user"]
    older = MassTransferJobFactory.create(owner=user, pseudonym_salt="older-salt")
    newer = MassTransferJobFactory.create(owner=user, pseudonym_salt="newer-salt")
    MassTransferJobFactory.create(owner=user, pseudonym_salt="")
    MassTransferJobFactory.create(owner=user, pseudonymize=False, pseudonym_salt="")
    MassTransferJobFactory.create(pseudonym_salt="foreign-salt")

    form = MassTransferJobForm(user=user)

    assert list(form.fields["previous_job"].queryset) == [newer, older]  # type: ignore[attr-defined]


@pytest.mark.django_db
def test_salt_of_the_previous_job_is_taken_over(form_env):
    previous = MassTransferJobFactory.create(owner=form_env["user"], pseudonym_salt="old-salt")

    form = _make_form(
        form_env, pseudonyms="previous_job", previous_job=previous.pk, pseudonym_salt="ignored"
    )

    assert form.is_valid(), form.errors
    assert form.save(commit=False).pseudonym_salt == "old-salt"


@pytest.mark.django_db
@pytest.mark.parametrize("is_staff", [False, True])
def test_foreign_job_is_rejected(form_env, is_staff: bool):
    form_env["user"].is_staff = is_staff
    foreign = MassTransferJobFactory.create(pseudonym_salt="foreign-salt")

    form = _make_form(form_env, pseudonyms="previous_job", previous_job=foreign.pk)

    assert not form.is_valid()
    assert len(form.errors["previous_job"]) == 1
    assert "foreign-salt" not in form.as_p()


@pytest.mark.django_db
def test_entered_salt_is_used(form_env):
    previous = MassTransferJobFactory.create(owner=form_env["user"], pseudonym_salt="old-salt")

    form = _make_form(
        form_env, pseudonyms="salt", previous_job=previous.pk, pseudonym_salt=" my-salt "
    )

    assert form.is_valid(), form.errors
    assert form.save(commit=False).pseudonym_salt == "my-salt"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "pseudonyms,field", [("previous_job", "previous_job"), ("salt", "pseudonym_salt")]
)
@pytest.mark.parametrize("submitted", [{}, {"previous_job": "", "pseudonym_salt": "  "}])
def test_chosen_pseudonyms_need_their_field(form_env, pseudonyms: str, field: str, submitted: dict):
    form = _make_form(form_env, pseudonyms=pseudonyms, **submitted)

    assert not form.is_valid()
    assert list(form.errors) == [field]


@pytest.mark.django_db
def test_too_long_salt_is_rejected(form_env):
    form = _make_form(form_env, pseudonyms="salt", pseudonym_salt="x" * 65)

    assert not form.is_valid()
    assert len(form.errors["pseudonym_salt"]) == 1


@pytest.mark.django_db
def test_random_pseudonyms_have_no_salt(form_env):
    form = _make_form(form_env, pseudonyms="random")

    assert form.is_valid(), form.errors
    job = form.save(commit=False)
    assert job.pseudonymize is True
    assert job.pseudonym_salt == ""


@pytest.mark.django_db
@pytest.mark.parametrize("pseudonyms", ["", "unknown"])
def test_unknown_pseudonyms_are_rejected(form_env, pseudonyms: str):
    form = _make_form(form_env, pseudonyms=pseudonyms)

    assert not form.is_valid()
    assert list(form.errors) == ["pseudonyms"]


@pytest.mark.django_db
@pytest.mark.parametrize("pseudonyms", ["new", "previous_job", "salt", "random"])
def test_pseudonyms_are_ignored_when_not_pseudonymizing(form_env, pseudonyms: str):
    add_permission(form_env["user"], MassTransferJob, "can_transfer_unpseudonymized")

    form = _make_form(form_env, pseudonymize=False, pseudonyms=pseudonyms)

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
    form = _make_form(form_env, pseudonymize=False, pseudonyms="salt", pseudonym_salt="my-salt")

    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonymize"] is True
    assert form.instance.pseudonym_salt == "my-salt"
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
            "pseudonyms": "new",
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

    form = _make_form(form_env, pseudonymize=False, pseudonyms="salt", pseudonym_salt="my-salt")

    assert form.is_valid(), form.errors
    assert form.cleaned_data["pseudonymize"] is False
    assert form.instance.pseudonym_salt == ""
    job = form.save(commit=False)
    assert job.pseudonymize is False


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
            "pseudonyms": "new",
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
            "pseudonyms": "new",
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
            "pseudonyms": "new",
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
            "pseudonyms": "new",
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
            "pseudonyms": "new",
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
            "pseudonyms": "new",
            "filters_json": json.dumps([{"modality": "CT"}]),
        },
        user=user,
    )
    assert not form.is_valid()
    assert "source" in form.errors
