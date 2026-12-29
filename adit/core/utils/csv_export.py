from typing import Any


def escape_formula(text: str) -> str:
    """Prefix text that a spreadsheet program would take for a formula with a single quote.

    CSV has no cell types, so a spreadsheet program treats a cell as a formula when its text
    starts with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return. Some importers trim
    leading whitespace first, so the first non-whitespace character is what counts.
    """
    if text.startswith(("\t", "\r")) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def format_cell(value: Any) -> Any:
    """Escape text for a CSV cell. Other values, such as negative numbers, stay as they are."""
    return escape_formula(value) if isinstance(value, str) else value
