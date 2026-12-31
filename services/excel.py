"""Reads the first sheet of an Excel file, one cell at a time.

openpyxl builds each row in full, however wide it is. A small file can unpack to
rows with thousands of columns, so this reader stops at the limit instead.
"""

from __future__ import annotations

import io
from typing import Any, Iterator, List, Tuple
from xml.etree.ElementTree import Element, iterparse

import pandas as pd
from openpyxl import load_workbook
from openpyxl.cell.read_only import EMPTY_CELL, ReadOnlyCell
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from openpyxl.worksheet._reader import CELL_TAG, ROW_TAG, WorkSheetParser

from config import MAX_COLUMNS, MAX_ROWS
from services.errors import UserError

TOO_LARGE = f"That file is too large. The limit is {MAX_ROWS:,} rows and {MAX_COLUMNS} columns."
# Some sheets carry empty, formatted cells far to the right. Skip those, but not without end.
_MAX_SPARE_CELLS = 1_000_000

# openpyxl reads every sheet to the end just to learn its size, and pandas ignores the answer.
ReadOnlyWorksheet._get_size = lambda self: None


def _rows(sheet: Any) -> Iterator[Tuple[Any, ...]]:
    with sheet._get_source() as source:
        parser = WorkSheetParser(
            source, sheet._shared_strings, data_only=True, epoch=sheet.parent.epoch,
            date_formats=sheet.parent._date_formats, timedelta_formats=sheet.parent._timedelta_formats)
        given, spare = 0, 0
        row: Element | None = None
        cells: List[Any] = []
        for event, element in iterparse(source, events=("start", "end")):
            if element.tag == ROW_TAG and event == "start":
                row, cells = element, []
                parser.row_counter = int(float(element.get("r") or parser.row_counter + 1))
                parser.col_counter = 0
            elif element.tag == CELL_TAG and event == "end":
                cell = parser.parse_cell(element)
                if cell["column"] > MAX_COLUMNS or len(cells) > MAX_COLUMNS:
                    spare += 1
                    if cell["value"] is not None or spare > _MAX_SPARE_CELLS:
                        raise UserError(TOO_LARGE)
                else:
                    cells.append(cell)
                if row is not None:
                    row.clear()
            elif element.tag == ROW_TAG:
                while given < parser.row_counter - 1:
                    given += 1
                    yield ()
                if given < parser.row_counter:
                    given += 1
                    line = [EMPTY_CELL] * max((cell["column"] for cell in cells), default=0)
                    for cell in cells:
                        line[cell["column"] - 1] = ReadOnlyCell(sheet, **cell)
                    yield tuple(line)
                element.clear()


def read_excel(data: bytes) -> pd.DataFrame:
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        sheet = book.worksheets[0]
        sheet._cells_by_row = lambda *_args, **_kwargs: _rows(sheet)
        return pd.read_excel(book, engine="openpyxl", nrows=MAX_ROWS + 1)
    finally:
        book.close()
