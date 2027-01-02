from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from pprint import pformat

import pytest
from adit_radis_shared.common.utils.testing_helpers import (
    add_user_to_group,
    create_and_login_example_user,
)
from django.conf import settings
from playwright.sync_api import Page, expect
from pydicom import DataElement, Dataset, dcmread
from pydicom._dicom_dict import DicomDictionary
from pydicom.config import IGNORE
from pydicom.datadict import private_dictionary_VR
from pydicom.dataset import FileMetaDataset
from pydicom.uid import UID, ExplicitVRLittleEndian, ImplicitVRLittleEndian, MRImageStorage
from pytest_django.live_server_helper import LiveServer

from adit.core.factories import DicomServerFactory
from adit.core.utils.auth_utils import grant_access
from adit.core.utils.dicom_operator import DicomOperator
from adit.core.utils.pseudonymizer import KEPT_PRIVATE_ELEMENTS, Pseudonymizer
from adit.upload.utils.testing_helpers import create_upload_group

BIRTH_DATE = "19700315"
OTHER_DATE = "20240131"

# A value for every VR. The ones with binary data and pixels are left out.
VALUES = {
    "AE": "AETITLE",
    "AS": "030Y",
    "AT": 0x00100010,
    "CS": "CODE",
    "DA": OTHER_DATE,
    "DS": "1.50",
    "DT": f"{OTHER_DATE}101530",
    "FD": 0.1,
    "FL": 1.5,
    "IS": "7",
    "LO": "Value",
    "LT": "Value",
    "PN": "Doe^John^M",
    "SH": "VAL1",
    "SL": -7,
    "SS": -7,
    "ST": "Value",
    "TM": "101530",
    "UC": "Value",
    "UI": "1.2.3.4.5",
    "UL": 7,
    "UR": "https://example.com",
    "US": 7,
    "US or SS": 7,
    "UT": "Value",
}


@pytest.fixture
def upload(
    live_server: LiveServer, page: Page, monkeypatch: pytest.MonkeyPatch
) -> Callable[[Path], dict[str, Dataset]]:
    """Upload a folder in the browser and return what arrives at the server by its name."""
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    server = DicomServerFactory.create(name="Test Server")
    grant_access(group, server, destination=True)

    # With a random seed, a shift could be a multiple of 24 hours, which keeps all times, or
    # the birth date could be shifted like the other dates
    monkeypatch.setattr("adit.upload.views.derive_anonymizer_seed", lambda *_: "seed")

    received: list[Dataset] = []
    monkeypatch.setattr(
        DicomOperator, "upload_images", lambda _, datasets: received.extend(datasets)
    )

    def _upload(folder: Path) -> dict[str, Dataset]:
        page.on("console", lambda msg: print(msg.text))
        page.goto(live_server.url + "/upload/jobs/new")
        page.get_by_label("Destination").select_option(label="DICOM Server Test Server")
        page.get_by_label("Pseudonym").fill("Pseudonym")
        page.get_by_label("Choose a directory").set_input_files(files=[folder])
        page.locator("button#uploadButton").click()
        expect(page.locator("p#uploadCompleteText")).to_contain_text(
            "Upload Successful!", timeout=30_000
        )
        return {ds.SeriesDescription: ds for ds in received}

    return _upload


def save_dataset(ds: Dataset, folder: Path, name: str) -> None:
    # The upload only accepts files of one patient
    ds.PatientID = "1001"
    ds.PatientName = "Doe^Jane"
    ds.PatientBirthDate = BIRTH_DATE
    # Identifies the dataset after the upload, as it is not pseudonymized
    ds.SeriesDescription = name
    ds.save_as(folder / name, enforce_file_format=True)


def create_dataset(transfer_syntax: UID = ExplicitVRLittleEndian) -> Dataset:
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = transfer_syntax
    ds.SOPClassUID = MRImageStorage
    ds.SOPInstanceUID = "1.2.3.4"
    return ds


def add_all_elements(ds: Dataset) -> None:
    """Add an element for each entry of the DICOM dictionary that is not there yet."""
    for tag, (vr, vm, _, _, keyword) in DicomDictionary.items():
        # Command, file meta, DICOMDIR and pixel data elements, items of sequences
        if tag >> 16 in (0x0000, 0x0002, 0x0004, 0x7FE0, 0xFFFE) or tag in ds or not keyword:
            continue
        if keyword == "SpecificCharacterSet":
            continue
        if vr == "SQ":
            item = Dataset()
            item.CodeMeaning = "Value"
            item.Date = OTHER_DATE
            item.ReferencedSOPInstanceUID = "1.2.3.4.5"
            ds.add_new(tag, vr, [item])
        elif vr in VALUES:
            count = int(vm.split("-")[0])
            ds.add_new(tag, vr[:2], VALUES[vr] if count == 1 else [VALUES[vr]] * count)


def add_private_elements(ds: Dataset, change_creator: Callable[[str], str] = str) -> None:
    """Add all private elements that are kept, and others that are not."""
    for (creator, group), offsets in KEPT_PRIVATE_ELEMENTS.items():
        block = ds.private_block(group, change_creator(creator), create=True)
        for offset in sorted(offsets | {0xFE}):
            try:
                vr = private_dictionary_VR(block.get_tag(offset), creator)
            except KeyError:
                vr = "FD"
            block.add_new(offset, vr, VALUES[vr])
        ds.private_block(group, "UNKNOWN", create=True).add_new(min(offsets), "LO", "Doe")
    ds.private_block(0x0029, "SIEMENS CSA HEADER", create=True).add_new(0x10, "OB", b"1.2.3\0")


def create_content_item(code: str, **values: str) -> Dataset:
    concept = Dataset()
    concept.CodeValue = code
    concept.CodingSchemeDesignator = "DCM"
    concept.CodeMeaning = "Value"
    item = Dataset()
    item.ConceptNameCodeSequence = [concept]
    for keyword, value in values.items():
        vr = {"Date": "DA", "Time": "TM", "DateTime": "DT", "TextValue": "UT"}[keyword]
        item.add(DataElement(keyword, vr, value, validation_mode=IGNORE))
    return item


def create_structured_report() -> Dataset:
    ds = create_dataset()
    ds.PatientBirthTime = "2345"
    birth_date_code, other_code = "121031", "121030"
    ds.ContentSequence = [
        create_content_item(birth_date_code, Date=BIRTH_DATE, Time="2345"),
        create_content_item(birth_date_code, Date=BIRTH_DATE),
        # The format of old images
        create_content_item(birth_date_code, Date="1970.03.15"),
        create_content_item(birth_date_code, DateTime=f"{BIRTH_DATE}2345"),
        create_content_item(birth_date_code, TextValue="March 15, 1970"),
        create_content_item(other_code, Date=OTHER_DATE, Time="2345"),
        create_content_item(other_code, DateTime=f"{OTHER_DATE}2345"),
        create_content_item(other_code, TextValue="Value"),
    ]
    return ds


def create_datasets() -> dict[str, Dataset]:
    datasets: dict[str, Dataset] = {}

    all_elements = create_dataset()
    item = Dataset()
    add_all_elements(item)
    all_elements.RequestAttributesSequence = [item]
    add_all_elements(all_elements)
    all_elements.DataSetTrailingPadding = b"Doe^Jane"
    datasets["all_elements"] = all_elements

    for name, transfer_syntax in [
        ("explicit", ExplicitVRLittleEndian),
        ("implicit", ImplicitVRLittleEndian),
    ]:
        ds = create_dataset(transfer_syntax)
        add_private_elements(ds)
        item = Dataset()
        add_private_elements(item)
        ds.RequestAttributesSequence = [item]
        datasets[f"private_{name}"] = ds

    ds = create_dataset()
    add_private_elements(ds, lambda creator: creator.upper().replace(" ", "  "))
    datasets["private_other_notation"] = ds

    datasets["structured_report"] = create_structured_report()

    # One image of each series in the samples
    series_uids: set[str] = set()
    for path in sorted((settings.BASE_PATH / "samples" / "dicoms").rglob("*.dcm")):
        ds = dcmread(path)
        if ds.SeriesInstanceUID not in series_uids:
            series_uids.add(ds.SeriesInstanceUID)
            datasets[f"sample_{len(series_uids)}"] = ds

    return datasets


def flatten(ds: Dataset, path: str = "") -> dict[str, DataElement]:
    elements: dict[str, DataElement] = {}
    for element in ds:
        element_path = f"{path}{element.keyword or element.tag}"
        elements[element_path] = element
        if element.VR == "SQ":
            for index, item in enumerate(element.value):
                elements |= flatten(item, f"{element_path}[{index}].")
    return elements


def get_action(original: DataElement | None, result: DataElement | None) -> str:
    """What was done to an element. The new values differ, as the libraries use other hashes."""
    if original is None:
        return "added"
    if result is None:
        return "removed"
    if original.VR == "SQ":
        return f"{len(result.value)} items"
    if original.value == result.value:
        return "kept"
    return "replaced" if result.value else "emptied"


def get_shift_hours(original: str, result: str) -> float:
    shift = datetime.strptime(original, "%Y%m%d%H%M") - datetime.strptime(result, "%Y%m%d%H%M")
    return shift.total_seconds() / 3600


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
# Some samples have values that don't conform to the standard
@pytest.mark.filterwarnings("ignore::UserWarning")
def test_upload_treats_elements_like_server(upload, tmp_path: Path):
    for name, ds in create_datasets().items():
        save_dataset(ds, tmp_path, f"{name}.dcm")

    uploaded = upload(tmp_path)

    differences: defaultdict[str, set[str]] = defaultdict(set)
    actions: set[str] = set()
    for path in tmp_path.iterdir():
        transferred = dcmread(path)
        Pseudonymizer(seed="seed").pseudonymize(transferred, "Pseudonym")

        original_elements = flatten(dcmread(path))
        transferred_elements = flatten(transferred)
        uploaded_elements = flatten(uploaded[path.name])
        for key in original_elements | transferred_elements | uploaded_elements:
            original = original_elements.get(key)
            on_server = get_action(original, transferred_elements.get(key))
            in_browser = get_action(original, uploaded_elements.get(key))
            actions.add(on_server)
            # The browser writes all text as UTF-8
            if on_server != in_browser and key != "SpecificCharacterSet":
                differences[f"{on_server} on server, {in_browser} in browser"].add(
                    f"{path.name}: {key}"
                )

    assert not differences, pformat(dict(differences))
    assert actions >= {"added", "emptied", "kept", "removed", "replaced"}


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_birth_date_is_shifted_independently_of_other_dates(upload, tmp_path: Path):
    save_dataset(create_structured_report(), tmp_path, "report.dcm")

    ds = upload(tmp_path)["report.dcm"]

    with_time, without_time, old_format, date_time, text, other, other_date_time, _ = (
        ds.ContentSequence
    )
    birth_date_shift = get_shift_hours(f"{BIRTH_DATE}2345", date_time.DateTime)
    other_shift = get_shift_hours(f"{OTHER_DATE}2345", other_date_time.DateTime)
    assert birth_date_shift != other_shift
    for shift in [birth_date_shift, other_shift]:
        assert 62 * 24 <= shift < 730 * 24

    # All birth dates are shifted by the same offset, and so are all other dates
    assert ds.PatientBirthDate + ds.PatientBirthTime == date_time.DateTime
    assert with_time.Date + with_time.Time == date_time.DateTime
    assert old_format.Date == without_time.Date != BIRTH_DATE
    assert text.TextValue == "REMOVED"
    assert other.Date + other.Time == other_date_time.DateTime


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("character_set", [None, "ISO_IR 100", "ISO_IR 192"])
def test_umlauts_stay_readable(upload, tmp_path: Path, character_set: str | None):
    ds = create_dataset()
    if character_set:
        ds.SpecificCharacterSet = character_set
    ds.StudyDescription = "Schädel"
    item = Dataset()
    item.CodeMeaning = "Übersicht"
    ds.ProcedureCodeSequence = [item]
    save_dataset(ds, tmp_path, "umlauts.dcm")

    uploaded = upload(tmp_path)["umlauts.dcm"]

    assert uploaded.StudyDescription == "Schädel"
    assert uploaded.ProcedureCodeSequence[0].CodeMeaning == "Übersicht"
