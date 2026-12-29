import re
from typing import Any

# A semicolon, a tab or a line break inside the text, followed by a formula character. Whitespace
# and quotes in between don't matter, as importers may drop them.
_FORMULA_AFTER_SEPARATOR = re.compile(r'([;\t\r\n])(?=(?:[^\S\t\r\n]|")*[=+\-@])')


def escape_formula(text: str) -> str:
    """Put a single quote before text that a spreadsheet program would take for a formula.

    CSV has no cell types, so a spreadsheet program treats a cell as a formula when its text
    starts with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return. Some importers trim
    leading whitespace first, so the first non-whitespace character is what counts.

    A program that doesn't use the comma as separator (e.g. Excel with German regional settings
    uses the semicolon) ignores the quoting of our cells. It also starts a new cell after a
    semicolon, a tab or a line break inside the text, so ``=``, ``+``, ``-`` and ``@`` are escaped
    there, too.
    """
    escaped = _FORMULA_AFTER_SEPARATOR.sub(r"\1'", text)
    if text.startswith(("\t", "\r")) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + escaped
    return escaped


def format_cell(value: Any) -> Any:
    """Escape text for a CSV cell. Other values, such as negative numbers, stay as they are."""
    return escape_formula(value) if isinstance(value, str) else value
