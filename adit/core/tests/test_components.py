"""Tests for the Cotton components in the ``templates/cotton`` folders of all ADIT apps."""

from collections.abc import Callable
from datetime import date, time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from adit_radis_shared.accounts.factories import UserFactory
from django.contrib.auth.models import AnonymousUser
from django.template import engines
from django.test import RequestFactory
from django.urls import reverse
from django_cotton.compiler_regex import CottonCompiler

from adit.batch_transfer.factories import BatchTransferTaskFactory
from adit.core.factories import DicomServerFactory

ADIT_DIR = Path(__file__).parents[2]

STUDY = {
    "StudyInstanceUID": "1.2",
    "StudyDate": date(2026, 1, 2),
    "StudyTime": time(10, 11),
}

Render = Callable[..., str]


class ElementCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.elements.append((tag, dict(attrs)))


def find_all(html: str, tag: str) -> list[dict[str, str | None]]:
    collector = ElementCollector()
    collector.feed(html)
    return [attrs for name, attrs in collector.elements if name == tag]


@pytest.fixture
def render(rf: RequestFactory) -> Render:
    def _render(source: str, **context: Any) -> str:
        request = rf.get("/")
        request.user = context.pop("user", AnonymousUser())
        # Templates from a string bypass the loader that compiles the Cotton syntax
        template = engines["django"].from_string(CottonCompiler().process(source))
        return template.render(context, request)

    return _render


@pytest.mark.parametrize(
    "path", sorted(ADIT_DIR.glob("*/templates/cotton/*.html")), ids=lambda p: p.stem
)
def test_component_declares_its_attributes(path: Path):
    # Undeclared attributes fall back to page variables of the same name
    assert "<c-vars " in path.read_text()


def test_message_modal(render: Render):
    html = render(
        "<c-message-modal id='errors' title='Errors'><pre>{{ text }}</pre></c-message-modal>",
        text="<b>\n  x",
    )

    [title] = find_all(html, "h5")
    modal = find_all(html, "div")[0]
    assert modal["id"] == "errors"
    assert modal["aria-labelledby"] == title["id"]
    assert "<pre>&lt;b&gt;\n  x</pre>" in html


@pytest.mark.django_db
@pytest.mark.parametrize("is_staff", [True, False])
def test_transfer_task_details(render: Render, is_staff: bool):
    task = BatchTransferTaskFactory.create(
        patient_id="0012", study_uid="1.2", series_uids=["1.2.3", "1.2.4"], log="<b>"
    )

    html = render(
        "<c-transfer-task-details :task='item' job-url='/jobs/7/' />",
        item=task,
        user=UserFactory.create(is_staff=is_staff),
    )

    study_url = reverse("dicom_explorer_study_detail", args=[task.source.pk, "1.2"])
    assert [link["href"] for link in find_all(html, "a")] == [
        "/jobs/7/",
        f"{study_url}?PatientID=0012",
        f"{study_url}series/1.2.3/?PatientID=0012",
        f"{study_url}series/1.2.4/?PatientID=0012",
    ]
    # Only the first of several series has a label
    assert html.count("Series Instance UID") == 1
    assert ("<pre>&lt;b&gt;</pre>" in html) is is_staff


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source,path",
    [
        ("<c-dicom-patient-infos :server='s' :patient='p' />", "patients/0012/"),
        (
            "<c-dicom-study-infos :server='s' :patient='p' :study='st' />",
            "studies/1.2/?PatientID=0012",
        ),
        (
            "<c-dicom-studies-table :server='s' :patient='p' :studies='studies' />",
            "studies/1.2/?PatientID=0012",
        ),
        (
            "<c-dicom-series-table :server='s' :patient='p' :study='st' :series-list='items' />",
            "studies/1.2/series/1.3/?PatientID=0012",
        ),
    ],
)
def test_dicom_components_link_to_the_explorer(render: Render, source: str, path: str):
    server = DicomServerFactory.create()

    html = render(
        source,
        s=server,
        p={"PatientID": "0012"},
        st=STUDY,
        studies=[STUDY],
        items=[{"SeriesInstanceUID": "1.3"}],
    )

    server_url = reverse("dicom_explorer_server_detail", args=[server.pk])
    assert [link["href"] for link in find_all(html, "a")] == [f"{server_url}{path}"]


@pytest.mark.django_db
def test_dicom_studies_table_works_without_a_patient(render: Render):
    # The list of studies on a server belongs to no single patient
    server = DicomServerFactory.create()

    html = render(
        "<c-dicom-studies-table :server='server' :patient='patient' :studies='studies' />",
        server=server,
        studies=[STUDY],
    )

    [link] = find_all(html, "a")
    assert link["href"] == reverse("dicom_explorer_study_detail", args=[server.pk, "1.2"])
