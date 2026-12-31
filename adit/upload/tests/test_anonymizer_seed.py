import json

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from adit_radis_shared.accounts.models import User
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group
from django.test import Client
from django.urls import reverse
from pytest_django.fixtures import Settings

from adit.core.factories import DicomServerFactory
from adit.core.utils.auth_utils import grant_access
from adit.upload.utils.anonymizer_seed import derive_anonymizer_seed
from adit.upload.utils.testing_helpers import create_upload_group

SECRET = "the-secret-of-the-server"


@pytest.fixture(autouse=True)
def anonymization_seed(settings: Settings):
    settings.ANONYMIZATION_SEED = SECRET


@pytest.fixture
def upload_form() -> tuple[User, dict[str, str]]:
    user = UserFactory.create()
    group = create_upload_group()
    add_user_to_group(user, group)
    server = DicomServerFactory.create()
    grant_access(group, server, destination=True)
    return user, {"pseudonym": "PSEUDO1", "destination": str(server.pk)}


def _submit(user: User, data: dict[str, str]):
    client = Client()
    client.force_login(user)
    return client.post(reverse("upload_create"), data, headers={"HX-Request": "true"})


def test_seed_depends_on_user_pseudonym_and_secret(settings: Settings):
    user, other_user = User(pk=1), User(pk=2)
    seed = derive_anonymizer_seed(user, "PSEUDO1")

    assert seed == derive_anonymizer_seed(user, "PSEUDO1")
    assert seed != derive_anonymizer_seed(user, "PSEUDO2")
    assert seed != derive_anonymizer_seed(other_user, "PSEUDO1")

    settings.ANONYMIZATION_SEED = "another-secret"
    assert seed != derive_anonymizer_seed(user, "PSEUDO1")


@pytest.mark.django_db
def test_browser_gets_the_same_seed_after_a_new_login(upload_form: tuple[User, dict[str, str]]):
    user, data = upload_form

    details = [
        json.loads(_submit(user, data).headers["HX-Trigger"])["chooseFolder"] for _ in range(2)
    ]

    assert details[0] == details[1]
    assert details[0] == {
        "pseudonym": "PSEUDO1",
        "seed": derive_anonymizer_seed(user, "PSEUDO1"),
    }


@pytest.mark.django_db
def test_seed_belongs_to_the_pseudonym_without_surrounding_spaces(
    upload_form: tuple[User, dict[str, str]],
):
    user, data = upload_form

    response = _submit(user, {**data, "pseudonym": " PSEUDO1 "})

    assert json.loads(response.headers["HX-Trigger"])["chooseFolder"] == {
        "pseudonym": "PSEUDO1",
        "seed": derive_anonymizer_seed(user, "PSEUDO1"),
    }


@pytest.mark.django_db
def test_invalid_form_does_not_start_the_upload(upload_form: tuple[User, dict[str, str]]):
    user, data = upload_form

    response = _submit(user, {**data, "pseudonym": ""})

    assert "HX-Trigger" not in response.headers


@pytest.mark.django_db
def test_secret_is_not_sent_to_the_browser(upload_form: tuple[User, dict[str, str]]):
    user, data = upload_form
    client = Client()
    client.force_login(user)

    page = client.get(reverse("upload_create"))
    response = _submit(user, data)

    assert page.status_code == response.status_code == 200
    assert SECRET not in page.text
    assert SECRET not in response.text
    assert SECRET not in str(response.headers)
