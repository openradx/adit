import hashlib
import hmac
import string
from collections.abc import Iterator

from dicognito.anonymizer import Anonymizer
from dicognito.datetimeanonymizer import DateTimeAnonymizer
from dicognito.element_anonymizer import ElementAnonymizer
from dicognito.idanonymizer import IDAnonymizer
from dicognito.randomizer import Randomizer
from dicognito.unwantedelements import UnwantedElementsStripper
from dicognito.value_keeper import ValueKeeper
from django.conf import settings
from pydicom import DataElement, Dataset
from pydicom.config import IGNORE
from pydicom.dataset import FileMetaDataset
from pydicom.multival import MultiValue

_PSEUDONYM_ALPHABET = string.ascii_uppercase + string.digits  # A-Z0-9

# The range from which dicognito takes the offset of the other dates
_MIN_BIRTH_DATE_OFFSET_HOURS = 62 * 24
_MAX_BIRTH_DATE_OFFSET_HOURS = 730 * 24

# The concept (DCM, 121031) "Subject Birth Date" of structured reports
_BIRTH_DATE_CONCEPT = ("DCM", "121031")

# The rules below go beyond what dicognito does. The DICOM Upload, whose library follows dicognito,
# needs the same ones, as data should not differ by the way it is pseudonymized.

# The only private elements that are kept, by private creator and group, as offsets in the block
# of the creator. They are purely technical values without which images can't be interpreted
# correctly. Never add elements with free text or binary data (such as the Siemens CSA headers,
# which contain original UIDs).
KEPT_PRIVATE_ELEMENTS: dict[tuple[str, int], frozenset[int]] = {
    # Number of images in a mosaic, b-value, diffusion gradient direction, b-matrix, bandwidth per
    # pixel in phase encoding direction, slice times of a mosaic
    ("SIEMENS MR HEADER", 0x0019): frozenset({0x0A, 0x0C, 0x0E, 0x27, 0x28, 0x29}),
    # b-value. Without the diffusion gradient direction, dcm2niix takes it for 0.
    ("GEMS_PARM_01", 0x0043): frozenset({0x39}),
    # Diffusion gradient direction
    ("GEMS_ACQU_01", 0x0019): frozenset({0xBB, 0xBC, 0xBD}),
    # b-value
    ("Philips Imaging DD 001", 0x2001): frozenset({0x03}),
    # Intercept and slope of the scaling to quantitative values, diffusion gradient direction
    ("Philips MR Imaging DD 001", 0x2005): frozenset({0x0D, 0x0E, 0xB0, 0xB1, 0xB2}),
    # Factors for the standardized uptake value and the activity concentration
    ("Philips PET Private Group", 0x7053): frozenset({0x00, 0x09}),
    # b-value, diffusion gradient direction and number of images in a mosaic of United Imaging (UIH)
    ("Image Private Header", 0x0065): frozenset({0x09, 0x37, 0x50}),
}

# Some Philips images have the name of the creator in upper case
_KEPT_OFFSETS = {
    (creator.upper(), group): offsets for (creator, group), offsets in KEPT_PRIVATE_ELEMENTS.items()
}

REPLACED_ID_ELEMENTS = ("AdmissionID", "ServiceEpisodeID")

REMOVED_ELEMENTS = (
    # Can name the hospital
    "IssuerOfAccessionNumberSequence",
    "IssuerOfAdmissionID",
    "IssuerOfAdmissionIDSequence",
    "IssuerOfPatientIDQualifiersSequence",
    "IssuerOfServiceEpisodeID",
    "IssuerOfServiceEpisodeIDSequence",
    # Free text that dicognito doesn't recognize as dates
    "PatientBirthDateInAlternativeCalendar",
    "PatientDeathDateInAlternativeCalendar",
    # Only fills up the file, but can contain anything
    "DataSetTrailingPadding",
)


def compute_pseudonym(seed: str, identifier: str, length: int) -> str:
    """Derive a pseudonym from a seed and identifier using SHA-256.

    Uses the same divmod extraction approach as dicognito's IDAnonymizer
    but with SHA-256 instead of MD5 for stability and security.
    """
    digest = hashlib.sha256((seed + identifier).encode("utf8")).digest()
    big_int = int.from_bytes(digest, "big")
    chars = []
    for _ in range(length):
        big_int, idx = divmod(big_int, len(_PSEUDONYM_ALPHABET))
        chars.append(_PSEUDONYM_ALPHABET[idx])
    return "".join(chars)


def compute_seed(pseudonym: str | None) -> str | None:
    """Derive the anonymizer seed of a pseudonym from PSEUDONYMIZATION_SALT.

    A Pseudonymizer created with this seed replaces UIDs and shifts dates the
    same way every time, so data of one pseudonym stays consistent across
    transfer tasks and DICOMweb requests, while different pseudonyms get
    unrelated results. Returns None, which leaves the Pseudonymizer random,
    if no salt is configured or no pseudonym is given.
    """
    salt = settings.PSEUDONYMIZATION_SALT
    if not salt or not pseudonym:
        return None
    return hmac.new(salt.encode("utf8"), pseudonym.encode("utf8"), hashlib.sha256).hexdigest()


class BirthDateAnonymizer(ElementAnonymizer):
    """Shifts the birth date independently of all other dates.

    dicognito shifts all dates of a dataset by one offset. As some dates are kept (see
    SKIP_ELEMENTS_ANONYMIZATION), it can be calculated from a shifted date of the same day. The
    offset of the birth date is therefore derived from the seed and the birth date itself, so
    that it is the same in all studies of a patient, but not for all patients with this seed.
    """

    def __init__(self, seed: str | None = None) -> None:
        self._randomizer = Randomizer(seed)

    def __call__(self, dataset: Dataset, data_element: DataElement) -> bool:
        if not self._is_birth_date(dataset, data_element):
            return False

        if data_element.keyword == "TextValue":
            # The format is unknown, but the element must not be empty
            data_element.value = "REMOVED"
            return True

        offset_range = _MAX_BIRTH_DATE_OFFSET_HOURS - _MIN_BIRTH_DATE_OFFSET_HOURS
        # Old images may have the format YYYY.MM.DD
        birth_date = str(data_element.value).replace(".", "")
        if data_element.VR == "DT":
            birth_date = birth_date[:8]
        random_int = self._randomizer.to_int(f"birth_date_offset{birth_date}")
        offset_hours = _MIN_BIRTH_DATE_OFFSET_HOURS + random_int % offset_range
        # Also shifts PatientBirthTime
        return DateTimeAnonymizer(-offset_hours)(dataset, data_element)

    def _is_birth_date(self, dataset: Dataset, data_element: DataElement) -> bool:
        if data_element.keyword == "PatientBirthDate":
            return True
        if data_element.keyword not in ("Date", "DateTime", "TextValue"):
            return False
        # A content item of a structured report can't be removed, as others may refer to it by
        # its position.
        return any(
            (concept.get("CodingSchemeDesignator"), concept.get("CodeValue")) == _BIRTH_DATE_CONCEPT
            for concept in dataset.get("ConceptNameCodeSequence") or []
        )

    def describe_actions(self) -> Iterator[str]:
        yield "Replace the birth date with a date that precedes the original"
        yield "Replace a birth date that is stored as text in a structured report"


class PrivateElementStripper(ElementAnonymizer):
    """Removes all private elements except those in KEPT_PRIVATE_ELEMENTS.

    Vendors can store anything in private elements, including names and IDs of the patient.
    """

    def __call__(self, dataset: Dataset, data_element: DataElement) -> bool:
        tag = data_element.tag
        if not tag.is_private:
            return False

        # The element that reserves the block for its creator is visited before the block. It is
        # kept, too, as the elements in the block have no meaning without it.
        creator_tag = tag if tag.is_private_creator else (tag.group, tag.element >> 8)
        creator = dataset.get(creator_tag)
        # Compare regardless of case and of the number of spaces inside the name
        name = " ".join(str(creator.value).upper().split()) if creator else ""
        kept_offsets = _KEPT_OFFSETS.get((name, tag.group), frozenset())

        if tag.is_private_creator:
            keep = bool(kept_offsets)
        else:
            keep = (tag.element & 0xFF) in kept_offsets
        if not keep:
            del dataset[tag]
        return True

    def describe_actions(self) -> Iterator[str]:
        yield "Remove private elements except for a few technical ones"


class Pseudonymizer:
    """
    A utility class for pseudonymizing (or anonymizing) DICOM data.
    """

    def __init__(
        self,
        anonymizer: Anonymizer | None = None,
        seed: str | None = None,
        keep_private_elements: bool = False,
    ) -> None:
        """
        Initialize the Pseudonymizer.

        Sets up the anonymizer instance and configures it to skip specific elements.
        If an existing Anonymizer is provided, it will be used instead of creating a new one.
        When a seed is provided, the anonymizer produces deterministic results —
        the same input always maps to the same output.

        Private elements can identify the patient. Only keep them in temporary files, for
        example because dcm2niix reads them, but never in data that leaves ADIT.
        """
        self._seed = seed
        self.anonymizer = anonymizer or self._setup_anonymizer(seed, keep_private_elements)

    def _setup_anonymizer(self, seed: str | None, keep_private_elements: bool) -> Anonymizer:
        """
        Set up the anonymizer instance and configure it to skip specific elements.

        :return: An instance of the Anonymizer class.
        """
        anonymizer = Anonymizer(seed=seed)
        for element in settings.SKIP_ELEMENTS_ANONYMIZATION:
            anonymizer.add_element_handler(ValueKeeper(element))
        anonymizer.add_element_handler(BirthDateAnonymizer(seed))
        anonymizer.add_element_handler(
            IDAnonymizer(Randomizer(seed), "", "", *REPLACED_ID_ELEMENTS)
        )
        anonymizer.add_element_handler(UnwantedElementsStripper(*REMOVED_ELEMENTS))
        if not keep_private_elements:
            anonymizer.add_element_handler(PrivateElementStripper())
        return anonymizer

    def pseudonymize(self, ds: Dataset, pseudonym: str) -> None:
        """
        Pseudonymize the given DICOM dataset using the anonymizer and the provided pseudonym.

        :param ds: The DICOM dataset to be pseudonymized.
        :param pseudonym: The pseudonym to be applied to the dataset.
        :raises ValueError: If the pseudonym is None or empty.
        """
        if not pseudonym:
            raise ValueError("A valid pseudonym must be provided for pseudonymization.")

        ds.walk(_drop_empty_person_name_components)
        self.anonymizer.anonymize(ds)
        ds.PatientID = pseudonym
        ds.PatientName = pseudonym

    def pseudonymize_series_uid(self, series_uid: str) -> str:
        """
        Return the UID that pseudonymize() gives to the series with the given UID.

        Useful when the pseudonymized UID is needed before the first image is available. The
        result only matches datasets that are pseudonymized by the same instance or by one
        with the same seed.

        :param series_uid: The original SeriesInstanceUID.
        :return: The pseudonymized SeriesInstanceUID.
        """
        ds = Dataset()
        ds.file_meta = FileMetaDataset()
        # A PACS may return a non-conformant UID, which pydicom doesn't check in received images
        ds.add(DataElement("SeriesInstanceUID", "UI", series_uid, validation_mode=IGNORE))
        self.anonymizer.anonymize(ds)
        return str(ds.SeriesInstanceUID)


def _drop_empty_person_name_components(_: Dataset, element: DataElement) -> None:
    """Remove empty components from multi-valued PN elements.

    dicognito (<= 0.19.0) only coerces truthy PersonName values to ``str`` before
    hashing them, so an empty component inside a multi-valued PN element (e.g.
    OtherPatientNames ``"Doe^John\\"``) raises ``TypeError`` and aborts the
    transfer of the whole series. Empty components carry no information, so we
    drop them before anonymization.
    """
    if element.VR != "PN" or not isinstance(element.value, MultiValue):
        return
    names = [str(name) for name in element.value if str(name)]
    element.value = names if len(names) > 1 else (names[0] if names else "")
