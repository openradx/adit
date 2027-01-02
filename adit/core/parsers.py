import re
from abc import ABC
from collections.abc import Iterator
from typing import IO, Any, TypeVar, cast
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.cell.cell import TYPE_ERROR, TYPE_NUMERIC

from .errors import (
    BatchFileContentError,
    BatchFileFormatError,
    BatchFileSizeError,
)
from .models import DicomTask
from .serializers import BatchTaskListSerializer, BatchTaskSerializer
from .utils.excel_export import decode_cell_text

T = TypeVar("T", bound=DicomTask)

# Text that stands for a missing value
_MISSING_VALUES = frozenset(
    ["#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan", "1.#IND", "1.#QNAN"]
    + ["<NA>", "N/A", "NA", "NULL", "NaN", "None", "n/a", "nan", "null"]
)

# A number format like "0000000", with which Excel shows the number 12345 as 0012345
_ZERO_PADDED_FORMAT = re.compile("0{2,}")

_MAX_LINES_IN_WARNING = 10


class BatchFileParser[T](ABC):
    serializer_class: type[BatchTaskSerializer] | None = None

    # Fields whose leading zeros matter, even if the Excel file stores them as numbers
    identifier_fields = ("patient_id", "accession_number", "pseudonym")

    def __init__(self, mapping: dict[str, str]) -> None:
        self.mapping = mapping
        self._number_lines: dict[str, list[int]] = {}

    def get_serializer(self, data: list[dict[str, str]]) -> BatchTaskListSerializer:
        if not self.serializer_class:
            raise ValueError("Unknown serializer class.")
        # many=True automatically returns the list serializer
        return cast(BatchTaskListSerializer, self.serializer_class(data=data, many=True))

    def parse(self, batch_file: IO, max_batch_size: int | None) -> list[T]:
        data: list[dict[str, str]] = []

        self._number_lines = {}

        for line, cells in self._read_rows(batch_file):
            data_row = {}

            row_empty = True
            for field, column in self.mapping.items():
                value = self._get_cell_text(field, cells.get(column), line)
                if value:
                    row_empty = False
                    data_row[field] = self.transform_value(field, value)

            if row_empty:
                continue

            data_row["lines"] = [line]

            data.append(data_row)

        if max_batch_size is not None and len(data) > max_batch_size:
            raise BatchFileSizeError(len(data), max_batch_size)

        serializer = self.get_serializer(data)

        if not serializer.is_valid():
            raise BatchFileContentError(
                self.mapping,
                data,
                cast(dict, serializer.errors),
            )

        return serializer.get_tasks()

    def get_number_warning(self) -> str | None:
        """Return a warning if the parsed file stores identifiers as plain numbers.

        Excel already dropped the leading zeros of such an identifier, so only the user can know
        whether it had any.
        """
        if not self._number_lines:
            return None

        columns: list[str] = []
        for column, lines in self._number_lines.items():
            label = "line" if len(lines) == 1 else "lines"
            text = f"{column} on {label} {', '.join(map(str, lines[:_MAX_LINES_IN_WARNING]))}"
            if len(lines) > _MAX_LINES_IN_WARNING:
                text += f" and {len(lines) - _MAX_LINES_IN_WARNING} more"
            columns.append(text)

        return (
            f"The batch file contains IDs that are stored as numbers ({'; '.join(columns)}). "
            "Excel removes the leading zeros of a number. If one of these IDs starts with a zero, "
            "format its column as text, enter the ID again and create a new job."
        )

    def _read_rows(self, batch_file: IO) -> Iterator[tuple[int, dict[str, Any]]]:
        """Yield the line number and the cells by column name of each row below the header."""
        workbook = None
        try:
            workbook = load_workbook(batch_file, read_only=True, data_only=True, keep_links=False)
            if not workbook.worksheets:
                raise BatchFileFormatError

            sheet = workbook.worksheets[0]
            # The dimensions that a file declares can be wrong
            sheet.reset_dimensions()

            # The sheet is only read while iterating, so a damaged one raises its errors here
            rows = enumerate(sheet.rows, start=1)
            _, header = next(rows, (1, ()))
            columns: dict[str, int] = {}
            for index, cell in enumerate(header):
                columns.setdefault(str(cell.value), index)

            for line, row in rows:
                yield (
                    line,
                    {column: row[index] for column, index in columns.items() if index < len(row)},
                )
        except (BadZipFile, KeyError, ValueError):
            raise BatchFileFormatError
        finally:
            if workbook is not None:
                workbook.close()

    def _get_cell_text(self, field: str, cell: Any, line: int) -> str:
        # We only extract strings and let the serializer handle the parsing
        # of the dates so that all errors are handled there.
        if cell is None or cell.value is None or cell.data_type == TYPE_ERROR:
            return ""

        if cell.data_type == TYPE_NUMERIC:
            return self._get_number_text(field, cell, line)

        text = str(cell.value)
        if text in _MISSING_VALUES:
            return ""
        return decode_cell_text(text.strip())

    def _get_number_text(self, field: str, cell: Any, line: int) -> str:
        number = cell.value
        is_integer = number == int(number)
        if is_integer:
            number = int(number)

        if field in self.identifier_fields:
            if is_integer and _ZERO_PADDED_FORMAT.fullmatch(cell.number_format):
                # The format has a zero for each digit, a minus sign comes on top
                sign = "-" if number < 0 else ""
                return sign + str(abs(number)).zfill(len(cell.number_format))
            self._number_lines.setdefault(self.mapping[field], []).append(line)
        return str(number)

    # Method that can be overridden to adapt the value for a specific field
    def transform_value(self, field: str, value: str):
        return value
