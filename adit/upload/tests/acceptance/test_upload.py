from pathlib import Path

import pytest
from adit_radis_shared.common.utils.testing_helpers import (
    add_user_to_group,
    create_and_login_example_user,
    login_user,
)
from faker import Faker
from playwright.sync_api import Page, expect
from pydicom import Dataset
from pydicom.dataset import FileMetaDataset
from pydicom.encaps import encapsulate, generate_frames
from pydicom.uid import ExplicitVRLittleEndian, JPEG2000Lossless, MRImageStorage
from pytest_django.live_server_helper import LiveServer

from adit.core.factories import DicomServerFactory
from adit.core.utils.auth_utils import grant_access
from adit.core.utils.dicom_dataset import QueryDataset
from adit.core.utils.dicom_operator import DicomOperator
from adit.core.utils.testing_helpers import setup_dimse_orthancs
from adit.upload.utils.testing_helpers import create_upload_group, get_sample_dicoms_folder

fake = Faker()


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_clear_files(live_server: LiveServer, page: Page):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()

    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[1], destination=True)
    folder = get_sample_dicoms_folder("1001")

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 2")
    page.get_by_label("Pseudonym").fill("Test pseudonym")
    page.get_by_label("Choose a directory").set_input_files(files=[folder])

    assert page.get_by_label("Choose a directory").input_value()

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#clearButton").click()

    expect(page.locator("button#uploadButton")).to_be_hidden()
    expect(page.locator("button#clearButton")).to_be_hidden()
    expect(page.locator("p#fileCountText")).to_be_hidden()

    assert not page.get_by_label("Choose a directory").input_value()


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_stop_upload(live_server: LiveServer, page: Page):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[1], destination=True)
    folder = get_sample_dicoms_folder("1001")

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 2")
    page.get_by_label("Pseudonym").fill("Test pseudonym")
    page.get_by_label("Choose a directory").set_input_files(files=[folder])

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#uploadButton").click()

    expect(page.locator("button#stopUploadButton")).to_be_visible()
    page.locator("button#stopUploadButton").click()

    page.wait_for_selector("p#uploadCompleteText")
    expect(page.locator("p#uploadCompleteText")).to_contain_text("Upload Cancelled")


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_upload_full(live_server: LiveServer, page: Page):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[1], destination=True)
    folder = get_sample_dicoms_folder("1001")

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 2")
    page.get_by_label("Pseudonym").fill("Test pseudonym")

    page.get_by_label("Choose a directory").set_input_files(files=[folder])

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#uploadButton").click()

    expect(page.locator("button#stopUploadButton")).to_be_visible()

    page.wait_for_selector("p#uploadCompleteText")

    expect(page.locator("p#uploadCompleteText")).to_contain_text("Upload Successful!")


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_upload_unsupported_file_type(
    live_server: LiveServer, page: Page, invalid_sample_files_folder: str
):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[1], destination=True)

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 2")
    page.get_by_label("Pseudonym").fill("Test pseudonym")

    page.get_by_label("Choose a directory").set_input_files(files=[invalid_sample_files_folder])

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#uploadButton").click()
    page.wait_for_selector("p#uploadCompleteText")

    expect(page.locator("p#uploadCompleteText")).to_contain_text("Upload Failed due to an Error")


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_upload_without_pseudonym(live_server: LiveServer, page: Page):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[1], destination=True)
    folder = get_sample_dicoms_folder("1001")

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 2")
    page.get_by_label("Choose a directory").set_input_files(files=[folder])

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#uploadButton").click()
    error_message = page.locator("#id_pseudonym_error")

    expect(error_message).to_contain_text("This field is required.")


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_upload_without_destination(live_server: LiveServer, page: Page):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[1], destination=True)
    folder = get_sample_dicoms_folder("1001")

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Pseudonym").fill("Test pseudonym")
    page.get_by_label("Choose a directory").set_input_files(files=[folder])

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#uploadButton").click()
    error_message = page.locator("#id_destination_error")

    expect(error_message).to_contain_text("This field is required.")


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "patient_id",
    [
        "1001",
        "1003",
        "1007",
    ],
)
def test_pseudonym_is_used_as_patientID(live_server: LiveServer, page: Page, patient_id: str):
    # Arrange
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[0], destination=True)
    test_pseudonym = "Patient #" + patient_id + str(fake.random_int(min=10, max=1000))
    folder = get_sample_dicoms_folder(patient_id)

    page.on("console", lambda msg: print(msg.text))

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 1")
    page.get_by_label("Pseudonym").fill(test_pseudonym)

    page.get_by_label("Choose a directory").set_input_files(files=[folder])

    expect(page.locator("button#uploadButton")).to_be_visible()
    expect(page.locator("button#clearButton")).to_be_visible()

    page.locator("button#uploadButton").click()

    expect(page.locator("button#stopUploadButton")).to_be_visible()

    page.wait_for_selector("p#uploadCompleteText")

    expect(page.locator("p#uploadCompleteText")).to_contain_text("Upload Successful!")

    destination_node = dimse_orthancs[0]
    orthanc_operator = DicomOperator(destination_node)
    found_patients = orthanc_operator.find_patients(QueryDataset.create(PatientID=test_pseudonym))
    found_patients_list = list(found_patients)

    assert found_patients_list[0].PatientID == test_pseudonym
    assert found_patients_list[0].NumberOfPatientRelatedStudies == 1


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_same_pseudonymized_values_after_new_login(live_server: LiveServer, page: Page):
    user = create_and_login_example_user(page, live_server.url)
    password = "another_secret_secret"
    user.set_password(password)
    user.save()
    group = create_upload_group()
    add_user_to_group(user, group)
    dimse_orthancs = setup_dimse_orthancs()
    grant_access(group, dimse_orthancs[0], destination=True)
    pseudonym = f"Relogin {fake.uuid4()}"
    operator = DicomOperator(dimse_orthancs[0])

    page.on("console", lambda msg: print(msg.text))

    uploads: list[list[tuple[str, str]]] = []
    for _ in range(2):
        page.context.clear_cookies()
        login_user(page, live_server.url, user.username, password)
        page.wait_for_url(lambda url: "/accounts/login" not in url)

        page.goto(live_server.url + "/upload/jobs/new")
        page.get_by_label("Destination").select_option(label="DICOM Server Orthanc Test Server 1")
        page.get_by_label("Pseudonym").fill(pseudonym)
        page.get_by_label("Choose a directory").set_input_files(
            files=[get_sample_dicoms_folder("1001")]
        )
        page.locator("button#uploadButton").click()
        expect(page.locator("p#uploadCompleteText")).to_contain_text("Upload Successful!")

        studies = operator.find_studies(QueryDataset.create(PatientID=pseudonym))
        uploads.append(sorted((s.StudyInstanceUID, str(s.StudyDate)) for s in studies))

    assert uploads[0]
    assert uploads[0] == uploads[1]


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "keyword, values, result",
    [
        ("PatientID", ["", ""], "Upload Successful!"),
        ("PatientID", ["1001", ""], "Upload refused"),
        ("PatientID", ["1001", "1002"], "Upload refused"),
        ("PatientBirthDate", ["", ""], "Upload Successful!"),
        ("PatientBirthDate", ["19700315", ""], "Upload refused"),
        ("PatientBirthDate", ["19700315", "19700316"], "Upload refused"),
    ],
)
def test_only_files_of_one_patient_are_accepted(
    live_server: LiveServer,
    page: Page,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keyword: str,
    values: list[str],
    result: str,
):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    server = DicomServerFactory.create(name="Test Server")
    grant_access(group, server, destination=True)
    monkeypatch.setattr(DicomOperator, "upload_images", lambda *_: None)

    for index, value in enumerate(values):
        ds = Dataset()
        ds.file_meta = FileMetaDataset()
        ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds.SOPClassUID = MRImageStorage
        ds.SOPInstanceUID = f"1.2.3.{index}"
        ds.PatientID = "1001"
        ds.PatientName = "Doe^Jane"
        ds.PatientBirthDate = "19700315"
        setattr(ds, keyword, value)
        ds.save_as(tmp_path / f"{index}.dcm", enforce_file_format=True)

    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Test Server")
    page.get_by_label("Pseudonym").fill("Test pseudonym")
    page.get_by_label("Choose a directory").set_input_files(files=[tmp_path])
    page.locator("button#uploadButton").click()

    expect(page.locator("p#uploadCompleteText")).to_contain_text(result)


@pytest.mark.acceptance
@pytest.mark.order("last")
@pytest.mark.django_db(transaction=True)
def test_compressed_frames_are_uploaded_without_copying_the_file_for_each(
    live_server: LiveServer, page: Page, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    user = create_and_login_example_user(page, live_server.url)
    group = create_upload_group()
    add_user_to_group(user, group)
    server = DicomServerFactory.create(name="Test Server")
    grant_access(group, server, destination=True)
    received: list[Dataset] = []
    monkeypatch.setattr(
        DicomOperator, "upload_images", lambda _, datasets: received.extend(datasets)
    )

    frames = [bytes([index]) * 1000 for index in range(100)]
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = JPEG2000Lossless
    ds.SOPClassUID = MRImageStorage
    ds.SOPInstanceUID = "1.2.3.4"
    ds.PatientID = "1001"
    ds.PatientName = "Doe^Jane"
    ds.PatientBirthDate = "19700315"
    ds.NumberOfFrames = len(frames)
    # Only with an offset table does dcmjs read each frame from the data of the whole file
    ds.PixelData = encapsulate(frames, has_bot=True)
    ds["PixelData"].VR = "OB"
    file = tmp_path / "multi_frame.dcm"
    ds.save_as(file, enforce_file_format=True)

    page.add_init_script("""
        window.copiedBytes = 0;
        const slice = ArrayBuffer.prototype.slice;
        ArrayBuffer.prototype.slice = function (...args) {
            const copy = slice.apply(this, args);
            window.copiedBytes += copy.byteLength;
            return copy;
        };
    """)
    page.goto(live_server.url + "/upload/jobs/new")
    page.get_by_label("Destination").select_option(label="DICOM Server Test Server")
    page.get_by_label("Pseudonym").fill("Test pseudonym")
    page.get_by_label("Choose a directory").set_input_files(files=[tmp_path])
    page.locator("button#uploadButton").click()
    expect(page.locator("p#uploadCompleteText")).to_contain_text("Upload Successful!")

    assert len(received) == 1
    assert list(generate_frames(received[0].PixelData, number_of_frames=len(frames))) == frames
    assert page.evaluate("window.copiedBytes") < 10 * file.stat().st_size
