from datetime import datetime, timedelta
from io import BytesIO

import pytest
from pydicom import Dataset, dcmread, dcmwrite
from pydicom.datadict import dictionary_VR, private_dictionary_VR, tag_for_keyword
from pydicom.dataset import FileMetaDataset
from pydicom.uid import UID, ExplicitVRLittleEndian, ImplicitVRLittleEndian

from adit.core.utils.pseudonymizer import (
    KEPT_PRIVATE_ELEMENTS,
    REMOVED_ELEMENTS,
    REPLACED_ID_ELEMENTS,
    Pseudonymizer,
    compute_pseudonym,
    compute_seed,
)


@pytest.fixture
def pseudonymizer():
    return Pseudonymizer()


def create_base_dataset() -> Dataset:
    """Create a minimal valid DICOM dataset for testing."""
    ds = Dataset()
    ds.PatientID = "ORIGINAL_ID"
    ds.PatientName = "Original^Name"
    ds.StudyInstanceUID = "1.2.3.4.5"
    ds.SeriesInstanceUID = "1.2.3.4.5.6"
    ds.SOPInstanceUID = "1.2.3.4.5.6.7"
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"  # CT Image Storage
    ds.Modality = "CT"
    ds.StudyDate = "20230101"
    ds.StudyTime = "120000"

    # Add file_meta as required by dicognito
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = UID(ds.SOPClassUID)
    file_meta.MediaStorageSOPInstanceUID = UID(ds.SOPInstanceUID)
    file_meta.TransferSyntaxUID = UID("1.2.840.10008.1.2")  # Implicit VR Little Endian
    ds.file_meta = file_meta

    return ds


class TestPseudonymizer:
    def test_pseudonymize_sets_patient_id_and_name(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        pseudonym = "TEST_PSEUDONYM"

        pseudonymizer.pseudonymize(ds, pseudonym)

        assert ds.PatientID == pseudonym
        assert ds.PatientName == pseudonym

    @pytest.mark.parametrize("seed", [None, "some-seed"])
    def test_pseudonymize_series_uid_matches_pseudonymized_dataset(self, seed: str | None):
        pseudonymizer = Pseudonymizer(seed=seed)
        ds = create_base_dataset()
        original_uid = str(ds.SeriesInstanceUID)

        series_uid = pseudonymizer.pseudonymize_series_uid(original_uid)
        pseudonymizer.pseudonymize(ds, "TEST_PSEUDONYM")

        assert series_uid == ds.SeriesInstanceUID
        assert series_uid != original_uid

    def test_pseudonymize_series_uid_accepts_nonconformant_uid(self, pseudonymizer: Pseudonymizer):
        series_uid = pseudonymizer.pseudonymize_series_uid("not-a-uid")

        assert UID(series_uid).is_valid

    def test_pseudonymize_with_empty_pseudonym_raises_error(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()

        with pytest.raises(ValueError, match="valid pseudonym must be provided"):
            pseudonymizer.pseudonymize(ds, "")

    def test_pseudonymize_with_none_pseudonym_raises_error(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()

        with pytest.raises(ValueError, match="valid pseudonym must be provided"):
            pseudonymizer.pseudonymize(ds, None)  # type: ignore

    @pytest.mark.filterwarnings("ignore:Invalid value for VR DT:UserWarning")
    def test_pseudonymize_with_frame_reference_datetime(self, pseudonymizer: Pseudonymizer):
        """Test that FrameReferenceDateTime elements don't cause anonymization to fail.

        This test verifies the fix for batch transfer tasks failing when DICOM files
        contain FrameReferenceDateTime elements with non-standard datetime formats.
        The FrameReferenceDateTime element should be skipped during anonymization.
        """
        ds = create_base_dataset()
        # Add FrameReferenceDateTime with a value that could cause parsing issues
        ds.FrameReferenceDateTime = "202301011200005"  # Non-standard format with extra digit
        pseudonym = "TEST_PSEUDONYM"

        # This should not raise an exception
        pseudonymizer.pseudonymize(ds, pseudonym)

        assert ds.PatientID == pseudonym
        assert ds.PatientName == pseudonym
        # FrameReferenceDateTime should be preserved (not anonymized)
        assert ds.FrameReferenceDateTime == "202301011200005"

    def test_pseudonymize_preserves_study_date_and_time(self, pseudonymizer: Pseudonymizer):
        """Test that StudyDate and StudyTime are preserved during anonymization."""
        ds = create_base_dataset()
        original_study_date = ds.StudyDate
        original_study_time = ds.StudyTime
        pseudonym = "TEST_PSEUDONYM"

        pseudonymizer.pseudonymize(ds, pseudonym)

        assert ds.StudyDate == original_study_date
        assert ds.StudyTime == original_study_time

    def test_pseudonymize_preserves_acquisition_datetime(self, pseudonymizer: Pseudonymizer):
        """Test that AcquisitionDateTime is preserved during anonymization."""
        ds = create_base_dataset()
        ds.AcquisitionDateTime = "20230101120000"
        pseudonym = "TEST_PSEUDONYM"

        pseudonymizer.pseudonymize(ds, pseudonym)

        assert ds.AcquisitionDateTime == "20230101120000"

    def test_pseudonymize_removes_common_phi(self, pseudonymizer: Pseudonymizer):
        """PHI sweep: identifying tags must not survive anonymization with their original values.

        The other tests only check that PatientID/PatientName are set and that the kept date
        fields survive. This guards the inverse: a future change to the de-identification path
        must not silently stop scrubbing a PHI field. We assert the *original* value is gone
        (using .get so a removed element passes too), not the specific replacement.
        """
        ds = create_base_dataset()
        ds.PatientBirthDate = "19800101"
        ds.PatientAddress = "123 Secret Street"
        ds.PatientTelephoneNumbers = "555-0100"
        ds.OtherPatientIDs = "OTHER-ID-999"
        ds.AccessionNumber = "ACC-123456"
        ds.ReferringPhysicianName = "Referring^Doctor"
        ds.PerformingPhysicianName = "Performing^Doctor"
        ds.InstitutionName = "Secret Hospital"
        ds.InstitutionAddress = "456 Hospital Road"

        pseudonymizer.pseudonymize(ds, "PSEUDONYM123")

        # Patient identity is replaced with the pseudonym ...
        assert ds.PatientID == "PSEUDONYM123"
        assert ds.PatientName == "PSEUDONYM123"
        # ... and none of the original identifying values survive in their fields.
        assert str(ds.get("PatientBirthDate", "")) != "19800101"
        assert str(ds.get("PatientAddress", "")) != "123 Secret Street"
        assert str(ds.get("PatientTelephoneNumbers", "")) != "555-0100"
        assert str(ds.get("OtherPatientIDs", "")) != "OTHER-ID-999"
        assert str(ds.get("AccessionNumber", "")) != "ACC-123456"
        assert str(ds.get("ReferringPhysicianName", "")) != "Referring^Doctor"
        assert str(ds.get("PerformingPhysicianName", "")) != "Performing^Doctor"
        assert str(ds.get("InstitutionName", "")) != "Secret Hospital"
        assert str(ds.get("InstitutionAddress", "")) != "456 Hospital Road"

    def test_trailing_padding_is_removed(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.DataSetTrailingPadding = b"Doe^Jane"

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert "DataSetTrailingPadding" not in ds

    def test_pseudonymize_regenerates_instance_uids(self, pseudonymizer: Pseudonymizer):
        """Study/Series/SOP UIDs are regenerated so the output can't be linked by original UID."""
        ds = create_base_dataset()
        original_study_uid = ds.StudyInstanceUID
        original_series_uid = ds.SeriesInstanceUID
        original_sop_uid = ds.SOPInstanceUID

        pseudonymizer.pseudonymize(ds, "PSEUDONYM123")

        assert ds.StudyInstanceUID != original_study_uid
        assert ds.SeriesInstanceUID != original_series_uid
        assert ds.SOPInstanceUID != original_sop_uid


def _parse(date: str) -> datetime:
    return datetime.strptime(date, "%Y%m%d")


class TestBirthDate:
    def _pseudonymize(self, seed: str | None, birth_date: str = "19800101") -> Dataset:
        ds = create_base_dataset()
        ds.InstanceCreationDate = ds.StudyDate
        ds.PatientBirthDate = birth_date
        ds.PatientBirthTime = "101500"
        Pseudonymizer(seed=seed).pseudonymize(ds, "PSEUDO")
        return ds

    @pytest.mark.parametrize("seed", ["seed-1", "seed-2", "seed-3"])
    def test_offset_differs_from_other_dates(self, seed: str):
        ds = self._pseudonymize(seed)

        other_offset = _parse(ds.StudyDate) - _parse(ds.InstanceCreationDate)
        birth_date_offset = _parse("19800101") - _parse(ds.PatientBirthDate)
        assert abs(birth_date_offset - other_offset) > timedelta(days=1)

    def test_offset_differs_between_birth_dates(self):
        offsets = {
            _parse(birth_date) - _parse(self._pseudonymize("seed", birth_date).PatientBirthDate)
            for birth_date in ["19800101", "19800102", "19551224"]
        }

        assert len(offsets) == 3

    @pytest.mark.filterwarnings("ignore:Invalid value for VR DA:UserWarning")
    def test_offset_does_not_depend_on_notation(self):
        old_notation = self._pseudonymize("seed", "1980.01.01")

        assert old_notation.PatientBirthDate == self._pseudonymize("seed").PatientBirthDate

    def test_offset_is_random_without_seed(self):
        birth_dates = {self._pseudonymize(None).PatientBirthDate for _ in range(10)}

        assert len(birth_dates) > 1

    def test_offset_is_between_two_months_and_two_years(self):
        for i in range(200):
            shifted = _parse(self._pseudonymize(f"seed-{i}").PatientBirthDate)
            assert timedelta(days=62) <= _parse("19800101") - shifted <= timedelta(days=730)

    def test_stable_output(self):
        """Birth dates must not change across code updates (breaks cross-transfer linking)."""
        ds = self._pseudonymize("my-salt")

        assert (ds.PatientBirthDate, ds.PatientBirthTime) == ("19781115", "191500")

    def test_empty_birth_date_stays_empty(self):
        assert self._pseudonymize("seed", "").PatientBirthDate == ""

    def test_dates_in_alternative_calendar_are_removed(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.PatientBirthDateInAlternativeCalendar = "13581011"
        ds.PatientDeathDateInAlternativeCalendar = "14011011"

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert "PatientBirthDateInAlternativeCalendar" not in ds
        assert "PatientDeathDateInAlternativeCalendar" not in ds

    @pytest.mark.parametrize(
        "keyword, value", [("Date", "19800101"), ("DateTime", "19800101101500.000000+0100")]
    )
    def test_birth_date_in_structured_report(self, keyword: str, value: str):
        def create_item(code: str) -> Dataset:
            concept = Dataset()
            concept.CodeValue = code
            concept.CodingSchemeDesignator = "DCM"
            item = Dataset()
            item.ValueType = keyword.upper()
            item.ConceptNameCodeSequence = [concept]
            setattr(item, keyword, value)
            return item

        ds = create_base_dataset()
        ds.PatientBirthDate = "19800101"
        ds.InstanceCreationDate = "19800101"
        container = Dataset()
        # Subject Birth Date and Study Date
        container.ContentSequence = [create_item("121031"), create_item("111060")]
        ds.ContentSequence = [container]

        Pseudonymizer(seed="seed").pseudonymize(ds, "PSEUDO")

        birth_date, study_date = (
            str(item[keyword].value)[:8] for item in ds.ContentSequence[0].ContentSequence
        )
        assert abs(_parse(birth_date) - _parse(ds.PatientBirthDate)) <= timedelta(days=1)
        assert abs(_parse(study_date) - _parse(ds.InstanceCreationDate)) <= timedelta(days=1)
        assert abs(_parse(birth_date) - _parse(study_date)) > timedelta(days=1)

    def test_birth_date_as_text_in_structured_report(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.ContentSequence = [Dataset(), Dataset()]
        # Subject Birth Date and Comment
        for item, code in zip(ds.ContentSequence, ["121031", "121106"]):
            item.ConceptNameCodeSequence = [Dataset()]
            item.ConceptNameCodeSequence[0].CodeValue = code
            item.ConceptNameCodeSequence[0].CodingSchemeDesignator = "DCM"
            item.TextValue = "1980-01-01"

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert [item.TextValue for item in ds.ContentSequence] == ["REMOVED", "1980-01-01"]


class TestPrivateElements:
    @staticmethod
    def _create_dataset(transfer_syntax_uid: UID = ExplicitVRLittleEndian) -> Dataset:
        """Create a dataset with private elements that is read from a file like a received one."""
        ds = create_base_dataset()
        ds.file_meta.TransferSyntaxUID = transfer_syntax_uid
        item = Dataset()
        for dataset in [ds, item]:
            # The first block belongs to another creator, so the known one gets another number
            block = dataset.private_block(0x0019, "OTHER", create=True)
            block.add_new(0x0C, "LO", "Doe^John")
            block = dataset.private_block(0x0019, "SIEMENS MR HEADER", create=True)
            block.add_new(0x08, "CS", "IMAGE NUM 4")
            block.add_new(0x0C, "IS", "1000")
            block.add_new(0x0E, "FD", [0.5, -0.5, 0.123456789])
            block = dataset.private_block(0x0029, "SIEMENS CSA HEADER", create=True)
            block.add_new(0x10, "OB", b"1.2.3.4.5\0")
        ds.RequestAttributesSequence = [item]

        buffer = BytesIO()
        dcmwrite(buffer, ds, enforce_file_format=True)
        buffer.seek(0)
        return dcmread(buffer)

    @pytest.mark.parametrize(
        "transfer_syntax_uid", [ExplicitVRLittleEndian, ImplicitVRLittleEndian]
    )
    def test_only_known_technical_elements_are_kept(
        self, pseudonymizer: Pseudonymizer, transfer_syntax_uid: UID
    ):
        ds = self._create_dataset(transfer_syntax_uid)

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        for dataset in [ds, ds.RequestAttributesSequence[0]]:
            private_elements = [element for element in dataset if element.tag.is_private]
            assert [element.tag for element in private_elements] == [
                (0x0019, 0x0011),
                (0x0019, 0x110C),
                (0x0019, 0x110E),
            ]
            creator, b_value, direction = [element.value for element in private_elements]
            assert creator == "SIEMENS MR HEADER"
            assert b_value == 1000
            assert list(direction) == [0.5, -0.5, 0.123456789]

    def test_known_element_in_other_group_is_removed(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.private_block(0x0021, "SIEMENS MR HEADER", create=True).add_new(0x0C, "LO", "Doe^John")

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert not [element for element in ds if element.tag.is_private]

    def test_element_without_creator_is_removed(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.add_new((0x0019, 0x100C), "LO", "Doe^John")

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert (0x0019, 0x100C) not in ds

    @pytest.mark.parametrize(
        "creator, group, offset",
        [
            ("SIEMENS MR  HEADER ", 0x0019, 0x0C),
            ("Philips Imaging DD 001", 0x2001, 0x03),
            ("PHILIPS IMAGING DD 001", 0x2001, 0x03),
            ("Image Private Header", 0x0065, 0x09),
        ],
    )
    def test_creator_is_compared_regardless_of_spaces_and_case(
        self, pseudonymizer: Pseudonymizer, creator: str, group: int, offset: int
    ):
        ds = create_base_dataset()
        block = ds.private_block(group, creator, create=True)
        block.add_new(offset, "FD", 50.0)
        block.add_new(0xFF, "LO", "Doe^John")

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert ds[group, 0x1000 + offset].value == 50
        assert (group, 0x10FF) not in ds

    def test_private_elements_can_be_kept(self):
        ds = self._create_dataset()

        Pseudonymizer(keep_private_elements=True).pseudonymize(ds, "PSEUDO")

        assert ds.PatientID == "PSEUDO"
        for dataset in [ds, ds.RequestAttributesSequence[0]]:
            assert dataset[0x0029, 0x1010].value.startswith(b"1.2.3.4.5")

    def test_kept_elements_are_numbers(self):
        """Text and binary data can contain anything, also information about the patient."""
        for (creator, group), offsets in KEPT_PRIVATE_ELEMENTS.items():
            if creator == "Image Private Header":
                continue  # Not in pydicom's private dictionary
            for offset in offsets:
                vr = private_dictionary_VR((group, 0x1000 + offset), creator)
                assert vr in {"DS", "FD", "FL", "IS", "US"}, (creator, hex(offset))


class TestAdmissionAndIssuers:
    def test_ids_are_replaced(self):
        def pseudonymize(admission_id: str) -> Dataset:
            ds = create_base_dataset()
            item = Dataset()
            for dataset in [ds, item]:
                dataset.AdmissionID = admission_id
                dataset.ServiceEpisodeID = "EPISODE-1"
            ds.RequestAttributesSequence = [item]
            Pseudonymizer(seed="seed").pseudonymize(ds, "PSEUDO")
            return ds

        ds = pseudonymize("ADMISSION-1")

        for keyword in REPLACED_ID_ELEMENTS:
            value = ds[keyword].value
            assert value and value not in {"ADMISSION-1", "EPISODE-1"}
            assert ds.RequestAttributesSequence[0][keyword].value == value
        assert ds.AdmissionID == pseudonymize("ADMISSION-1").AdmissionID
        assert ds.AdmissionID != pseudonymize("ADMISSION-2").AdmissionID

    def test_unwanted_elements_are_removed(self, pseudonymizer: Pseudonymizer):
        issuer = Dataset()
        issuer.LocalNamespaceEntityID = "Example Hospital"
        values = {"SQ": [issuer], "OB": b"Example Hospital"}
        ds = create_base_dataset()
        item = Dataset()
        for dataset in [ds, item]:
            for keyword in REMOVED_ELEMENTS:
                tag = tag_for_keyword(keyword)
                assert tag is not None
                setattr(dataset, keyword, values.get(dictionary_VR(tag), "Example Hospital"))
        ds.RequestAttributesSequence = [item]

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        for dataset in [ds, ds.RequestAttributesSequence[0]]:
            assert not [keyword for keyword in REMOVED_ELEMENTS if keyword in dataset]


class TestComputePseudonym:
    def test_deterministic_same_seed(self):
        """Same seed + same identifier always produces the same pseudonym."""
        result1 = compute_pseudonym("fixed-seed", "PAT1", 14)
        result2 = compute_pseudonym("fixed-seed", "PAT1", 14)
        assert result1 == result2

    def test_different_seeds_produce_different_pseudonyms(self):
        result1 = compute_pseudonym("seed-a", "PAT1", 14)
        result2 = compute_pseudonym("seed-b", "PAT1", 14)
        assert result1 != result2

    def test_different_identifiers_produce_different_pseudonyms(self):
        result1 = compute_pseudonym("fixed-seed", "PAT1", 14)
        result2 = compute_pseudonym("fixed-seed", "PAT2", 14)
        assert result1 != result2

    def test_length(self):
        assert len(compute_pseudonym("seed", "PAT1", 14)) == 14
        assert len(compute_pseudonym("seed", "PAT1", 8)) == 8

    def test_pseudonym_is_uppercase_alphanumeric(self):
        result = compute_pseudonym("alpha-seed", "SOME_PATIENT", 14)
        assert result.isalnum()
        assert result == result.upper()

    def test_stable_output(self):
        """Pseudonyms must not change across code updates (breaks cross-transfer linking)."""
        assert compute_pseudonym("my-salt", "PAT1", 12) == "81T9LZGKTAM3"
        assert compute_pseudonym("my-salt", "PAT1", 14) == "81T9LZGKTAM3UV"


class TestComputeSeed:
    def test_no_seed_without_salt(self, settings):
        settings.PSEUDONYMIZATION_SALT = ""
        assert compute_seed("PSEUDO1") is None

    def test_no_seed_without_pseudonym(self, settings):
        settings.PSEUDONYMIZATION_SALT = "my-salt"
        assert compute_seed(None) is None
        assert compute_seed("") is None

    def test_same_pseudonym_gets_same_seed(self, settings):
        settings.PSEUDONYMIZATION_SALT = "my-salt"
        assert compute_seed("PSEUDO1") == compute_seed("PSEUDO1")

    def test_different_pseudonyms_get_different_seeds(self, settings):
        settings.PSEUDONYMIZATION_SALT = "my-salt"
        assert compute_seed("PSEUDO1") != compute_seed("PSEUDO2")

    def test_different_salts_give_different_seeds(self, settings):
        settings.PSEUDONYMIZATION_SALT = "salt-a"
        seed_a = compute_seed("PSEUDO1")
        settings.PSEUDONYMIZATION_SALT = "salt-b"
        assert compute_seed("PSEUDO1") != seed_a

    def test_stable_output(self, settings):
        """Seeds must not change across code updates (breaks linking with earlier transfers)."""
        settings.PSEUDONYMIZATION_SALT = "my-salt"
        assert (
            compute_seed("PSEUDO1")
            == "612242990613eece25a66b942cfa29419d73b63432962b4222279b0c2332432b"
        )


class TestSeededPseudonymization:
    """Each transfer task and DICOMweb request creates its own Pseudonymizer, so the
    seed alone has to make their results match."""

    def _pseudonymize(self, pseudonym: str, study_uid: str = "1.2.3.4.5") -> Dataset:
        ds = create_base_dataset()
        ds.StudyInstanceUID = study_uid
        ds.FrameOfReferenceUID = "1.2.3.4.9"
        ds.PatientBirthDate = "19800101"
        Pseudonymizer(seed=compute_seed(pseudonym)).pseudonymize(ds, pseudonym)
        return ds

    def test_same_pseudonym_gets_same_uids(self, settings):
        settings.PSEUDONYMIZATION_SALT = "my-salt"

        first = self._pseudonymize("PSEUDO1")
        second = self._pseudonymize("PSEUDO1")

        assert first.StudyInstanceUID == second.StudyInstanceUID
        assert first.SeriesInstanceUID == second.SeriesInstanceUID
        assert first.SOPInstanceUID == second.SOPInstanceUID
        assert first.file_meta.MediaStorageSOPInstanceUID == second.SOPInstanceUID

    def test_studies_of_same_pseudonym_are_consistent(self, settings):
        settings.PSEUDONYMIZATION_SALT = "my-salt"

        first = self._pseudonymize("PSEUDO1", study_uid="1.2.3.4.5")
        second = self._pseudonymize("PSEUDO1", study_uid="1.2.3.4.8")

        assert first.StudyInstanceUID != second.StudyInstanceUID
        assert first.FrameOfReferenceUID == second.FrameOfReferenceUID
        assert first.PatientBirthDate == second.PatientBirthDate
        assert first.PatientBirthDate != "19800101"

    def test_different_pseudonyms_get_different_uids(self, settings):
        settings.PSEUDONYMIZATION_SALT = "my-salt"

        first = self._pseudonymize("PSEUDO1")
        second = self._pseudonymize("PSEUDO2")

        assert first.StudyInstanceUID != second.StudyInstanceUID
        assert first.SeriesInstanceUID != second.SeriesInstanceUID
        assert first.SOPInstanceUID != second.SOPInstanceUID

    def test_without_salt_every_pseudonymizer_differs(self, settings):
        settings.PSEUDONYMIZATION_SALT = ""

        first = self._pseudonymize("PSEUDO1")
        second = self._pseudonymize("PSEUDO1")

        assert first.StudyInstanceUID != second.StudyInstanceUID


class TestPseudonymizePersonNameEdgeCases:
    """dicognito 0.19.0 crashes on falsy (empty) PersonName components inside
    multi-valued PN elements (e.g. OtherPatientNames "Doe^John\\"), which aborted
    C-GET transfers in production. The pseudonymizer must tolerate these values."""

    def test_empty_component_in_multivalued_person_name(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.OtherPatientNames = ["Doe^John", ""]

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert "Doe^John" not in [str(n) for n in ds.OtherPatientNames]

    def test_trailing_backslash_person_name(self, pseudonymizer: Pseudonymizer):
        ds = create_base_dataset()
        ds.OtherPatientNames = "Doe^John\\"

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert "Doe^John" not in str(ds.OtherPatientNames)

    def test_empty_person_name_in_sequence_item(self, pseudonymizer: Pseudonymizer):
        from pydicom.sequence import Sequence

        ds = create_base_dataset()
        item = Dataset()
        item.PersonName = ["Doe^John", ""]
        ds.OtherPatientIDsSequence = Sequence([item])

        pseudonymizer.pseudonymize(ds, "PSEUDO")

        assert "Doe^John" not in [str(n) for n in ds.OtherPatientIDsSequence[0].PersonName]
