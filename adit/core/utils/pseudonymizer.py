import hashlib
import hmac
import string
from collections.abc import Iterator

from dicognito.anonymizer import Anonymizer
from dicognito.datetimeanonymizer import DateTimeAnonymizer
from dicognito.element_anonymizer import ElementAnonymizer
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
        if data_element.keyword != "PatientBirthDate":
            return False

        offset_range = _MAX_BIRTH_DATE_OFFSET_HOURS - _MIN_BIRTH_DATE_OFFSET_HOURS
        # Old images may have the format YYYY.MM.DD
        birth_date = str(data_element.value).replace(".", "")
        random_int = self._randomizer.to_int(f"birth_date_offset{birth_date}")
        offset_hours = _MIN_BIRTH_DATE_OFFSET_HOURS + random_int % offset_range
        # Also shifts PatientBirthTime
        return DateTimeAnonymizer(-offset_hours)(dataset, data_element)

    def describe_actions(self) -> Iterator[str]:
        yield "Replace PatientBirthDate with a date that precedes the original"


class Pseudonymizer:
    """
    A utility class for pseudonymizing (or anonymizing) DICOM data.
    """

    def __init__(
        self,
        anonymizer: Anonymizer | None = None,
        seed: str | None = None,
    ) -> None:
        """
        Initialize the Pseudonymizer.

        Sets up the anonymizer instance and configures it to skip specific elements.
        If an existing Anonymizer is provided, it will be used instead of creating a new one.
        When a seed is provided, the anonymizer produces deterministic results —
        the same input always maps to the same output.
        """
        self._seed = seed
        self.anonymizer = anonymizer or self._setup_anonymizer(seed=seed)

    def _setup_anonymizer(self, seed: str | None = None) -> Anonymizer:
        """
        Set up the anonymizer instance and configure it to skip specific elements.

        :return: An instance of the Anonymizer class.
        """
        anonymizer = Anonymizer(seed=seed)
        for element in settings.SKIP_ELEMENTS_ANONYMIZATION:
            anonymizer.add_element_handler(ValueKeeper(element))
        anonymizer.add_element_handler(BirthDateAnonymizer(seed))
        # Free text that dicognito doesn't recognize as dates
        anonymizer.add_element_handler(
            UnwantedElementsStripper(
                "PatientBirthDateInAlternativeCalendar",
                "PatientDeathDateInAlternativeCalendar",
            )
        )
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
