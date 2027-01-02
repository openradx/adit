import pytest
from adit_radis_shared.accounts.factories import UserFactory
from adit_radis_shared.common.utils.testing_helpers import add_user_to_group
from django.conf import settings
from django.test import Client
from django.urls import reverse

from adit.core.utils.pseudonymizer import KEPT_PRIVATE_ELEMENTS, REMOVED_ELEMENTS
from adit.upload.utils.anonymizer_rules import get_anonymizer_rules
from adit.upload.utils.testing_helpers import create_upload_group


def test_rules_contain_all_elements():
    rules = get_anonymizer_rules()

    assert len(rules["kept_tags"]) == len(settings.SKIP_ELEMENTS_ANONYMIZATION)
    assert "00080020" in rules["kept_tags"]  # StudyDate
    assert len(rules["removed_tags"]) == len(REMOVED_ELEMENTS)
    assert "00380011" in rules["removed_tags"]  # IssuerOfAdmissionID
    assert len(rules["kept_private_tags"]) == len(KEPT_PRIVATE_ELEMENTS)
    assert {
        "creator": "PHILIPS MR IMAGING DD 001",
        "group": "2005",
        "offsets": ["0D", "0E", "B0", "B1", "B2"],
    } in rules["kept_private_tags"]


@pytest.mark.django_db
def test_upload_page_contains_rules(client: Client):
    user = UserFactory.create()
    add_user_to_group(user, create_upload_group())
    client.force_login(user)

    response = client.get(reverse("upload_create"))

    assert response.status_code == 200
    assert response.context["anonymizer_rules"] == get_anonymizer_rules()
    assert 'id="anonymizer-rules"' in response.content.decode()
