import math
import re
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from io import BytesIO
from typing import Any, cast

from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import Cell, WriteOnlyCell
from openpyxl.styles import Font
from openpyxl.styles.numbers import FORMAT_TEXT
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

EXCEL_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# Limits of the xlsx format. The length of a text is counted in UTF-16 code units.
MAX_ROWS = 1_048_576
MAX_TEXT_LENGTH = 32_767
# Excel keeps 15 significant digits of a number.
MAX_INTEGER = 10**15 - 1

MAX_NOTES = 1_000

# Characters that XML, and so an xlsx file, can't contain.
_INVALID_CHARACTERS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

# Excel reads e.g. "_x0041_" as the character with this code, unless its underscore is escaped.
_CHARACTER_CODE = re.compile("_(?=x[0-9A-Fa-f]{4}_)")
_ESCAPED_CHARACTER_CODE = re.compile("_x005F_(?=x[0-9A-Fa-f]{4}_)")


class TooManyRowsError(Exception):
    """The rows don't fit on one Excel sheet."""

    def __init__(self) -> None:
        super().__init__(f"An Excel sheet can hold at most {MAX_ROWS - 1:,} rows below its header.")


class ExcelExport:
    """An Excel file that is written row by row, so that its rows need not fit into memory.

    Text always ends up unchanged in string cells: Excel neither takes it for a formula nor turns
    an ID like "0012345" into a number, also if a user types one into such a cell. What an Excel
    file can't hold is replaced visibly in the cell and listed on a "Notes" sheet, which only
    exists if there is something to list.
    """

    def __init__(self) -> None:
        self._workbook = Workbook(write_only=True)
        self._notes: list[tuple[str, str, str]] = []
        self._notes_count = 0

    def add_sheet(self, title: str, header: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
        """Add a sheet with a header row.

        Raises:
            TooManyRowsError: There are more rows than a sheet can hold.
        """
        sheet = cast(Worksheet, self._workbook.create_sheet(title))
        sheet.freeze_panes = "A2"
        for column, name in enumerate(header, start=1):
            # Excel shows a date only as "####" if its column is too narrow
            width = min(max(20, len(name) + 2), 60)
            sheet.column_dimensions[get_column_letter(column)].width = width

        header_cells = [
            self._create_cell(sheet, 1, column, name) for column, name in _count(header)
        ]
        for cell in header_cells:
            if cell is not None:
                cell.font = Font(bold=True)
        sheet.append(header_cells)

        try:
            for row_number, row in enumerate(rows, start=2):
                if row_number > MAX_ROWS:
                    raise TooManyRowsError
                sheet.append(
                    [
                        self._create_cell(sheet, row_number, column, value)
                        for column, value in _count(row)
                    ]
                )
        except Exception:
            # openpyxl only removes its temporary files when it saves the workbook
            self._workbook.save(BytesIO())
            raise

    def save(self) -> bytes:
        """Finish the file and return its content. Nothing can be added afterwards."""
        if self._notes:
            notes = list(self._notes)
            if self._notes_count > len(notes):
                notes.append(("", "", f"{self._notes_count - len(notes):,} more cells"))
            self.add_sheet("Notes", ["Sheet", "Cell", "Note"], notes)

        file = BytesIO()
        self._workbook.save(file)
        return file.getvalue()

    def _create_cell(self, sheet: Worksheet, row: int, column: int, value: Any) -> Cell | None:
        value = _to_cell_value(value)
        if value is None:
            return None

        if not isinstance(value, str):
            return WriteOnlyCell(sheet, value)

        if value == "":
            cell = WriteOnlyCell(sheet)
            cell.number_format = FORMAT_TEXT
            return cell

        text, notes = _to_cell_text(value)
        if notes:
            self._notes_count += 1
            if len(self._notes) < MAX_NOTES:
                position = f"{get_column_letter(column)}{row}"
                self._notes.append((sheet.title, position, " ".join(notes)))

        cell = WriteOnlyCell(sheet, text)
        # openpyxl guesses the type from the text, e.g. a formula if it starts with "=". The quote
        # prefix is a cell style, not part of the text. It keeps the cell a string when a user
        # edits its text, the text format when a user types a new one, e.g. an ID with leading
        # zeros.
        cell.data_type = "s"
        cell.quotePrefix = True
        cell.number_format = FORMAT_TEXT
        return cell


def create_excel_response(export: ExcelExport, filename: str) -> HttpResponse:
    response = HttpResponse(export.save(), content_type=EXCEL_CONTENT_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def decode_cell_text(text: str) -> str:
    """Restore text like "_x0041_", which openpyxl reads from an Excel file in its escaped form."""
    return _ESCAPED_CHARACTER_CODE.sub("_", text)


def _count(values: Sequence[Any]) -> Iterable[tuple[int, Any]]:
    return enumerate(values, start=1)


def _to_cell_value(value: Any) -> Any:
    """Convert a value to one that Excel can represent, to text if there is no such type."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return value if abs(value) <= MAX_INTEGER else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, datetime) and timezone.is_aware(value):
        # Excel has no time zones
        value = timezone.make_naive(value)
    if isinstance(value, date):
        # The calendar of Excel starts in 1900
        return value if value.year >= 1900 else value.isoformat()
    return str(value)


def _to_cell_text(text: str) -> tuple[str, list[str]]:
    """Return the text as a cell can hold it, and notes about what had to be changed."""
    notes = []

    text, invalid_count = _INVALID_CHARACTERS.subn("\N{REPLACEMENT CHARACTER}", text)
    if invalid_count:
        notes.append(f"{invalid_count:,} control characters replaced by \N{REPLACEMENT CHARACTER}.")

    text = text.replace("\r\n", "\n").replace("\r", "\n")

    length = _utf16_length(text)
    text = _CHARACTER_CODE.sub("_x005F_", text)
    if _utf16_length(text) > MAX_TEXT_LENGTH:
        note = f"Text shortened, it has {length:,} characters."
        notes.append(note)
        suffix = f" [... {note}]"
        encoded = text.encode("utf-16-le")[: 2 * (MAX_TEXT_LENGTH - len(suffix))]
        text = encoded.decode("utf-16-le", errors="ignore") + suffix

    return text, notes


def _utf16_length(text: str) -> int:
    if 2 * len(text) <= MAX_TEXT_LENGTH:
        return len(text)
    return len(text.encode("utf-16-le")) // 2
