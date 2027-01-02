from adit_radis_shared.accounts.models import User
from django.conf import settings
from django.utils.crypto import salted_hmac


def derive_anonymizer_seed(user: User, pseudonym: str) -> str:
    """Derive the seed with which the browser pseudonymizes the files of an upload.

    The same user and pseudonym always result in the same seed, so studies uploaded one after
    the other fit together. Whoever knows a seed can calculate the date shift and test guesses of
    the original identifiers. The browser gets it, so it must not be ANONYMIZATION_SEED itself,
    and it depends on the user, as otherwise everyone who may upload could request the seed of
    another user's pseudonym.
    """
    return salted_hmac(
        "adit.upload.anonymizer_seed",
        f"{user.pk}:{pseudonym}",
        secret=settings.ANONYMIZATION_SEED,
        algorithm="sha256",
    ).hexdigest()
