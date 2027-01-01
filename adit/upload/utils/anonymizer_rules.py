from typing import Any

from django.conf import settings
from pydicom.tag import Tag

from adit.core.utils.pseudonymizer import KEPT_PRIVATE_ELEMENTS, REMOVED_ELEMENTS


def get_anonymizer_rules() -> dict[str, Any]:
    """Return what the Pseudonymizer does differently from dicognito, for the browser.

    The browser gets these lists from the server, so that they can't differ between transfers and
    uploads. How they are applied is implemented twice, in Pseudonymizer and in anonymizer.js.
    """
    return {
        "kept_tags": [_format_tag(name) for name in settings.SKIP_ELEMENTS_ANONYMIZATION],
        "removed_tags": [_format_tag(name) for name in REMOVED_ELEMENTS],
        "kept_private_tags": [
            {
                "creator": creator.upper(),
                "group": f"{group:04X}",
                "offsets": [f"{offset:02X}" for offset in sorted(offsets)],
            }
            for (creator, group), offsets in KEPT_PRIVATE_ELEMENTS.items()
        ],
    }


def _format_tag(keyword: str) -> str:
    return f"{Tag(keyword):08X}"
