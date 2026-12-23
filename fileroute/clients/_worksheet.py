"""Shared worksheet bounds, value validation and HTTP outcome handling."""

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any

from requests import Response

from fileroute.exceptions import RemoteApiError, WorksheetWriteUnconfirmed
from fileroute.tabular import Grid, _check_grid

DEFAULT_MAX_CELLS = 100_000
Request = Callable[..., Response]


def _coordinates(cell: str) -> tuple[int, int]:
    match = re.fullmatch(r"([A-Za-z]{1,3})([1-9][0-9]{0,6})", cell)
    if not match:
        raise ValueError("Use a bounded worksheet-local A1 address")
    column = 0
    for letter in match[1].upper():
        column = 26 * column + ord(letter) - ord("A") + 1
    return int(match[2]) - 1, column - 1


@dataclass(frozen=True)
class Bounds:
    """Zero-based origin and dimensions. Excel and Sheets use different grid limits."""

    row: int
    column: int
    height: int
    width: int

    @classmethod
    def parse(cls, address: str, max_cells: int) -> "Bounds":
        first, separator, last = address.partition(":")
        row, column = _coordinates(first)
        end_row, end_column = _coordinates(last if separator else first)
        height = end_row - row + 1
        width = end_column - column + 1
        if (
            min(height, width) < 1
            or type(max_cells) is not int
            or height * width > max_cells
        ):
            raise ValueError("Reversed range or worksheet cell limit exceeded")
        return cls(row, column, height, width)

    def check_write(self, values: Grid) -> None:
        if len(values) != self.height:
            raise ValueError("Expected one row for every target row")
        _check_grid(values, self.width)
        if any(cell == "" for row in values for cell in row):
            raise ValueError("Empty text can clear a cell. Use None to skip it")
        if all(cell is None for row in values for cell in row):
            raise ValueError("Write requires at least one non-skipped value")

    def grid(self, rows: Any, *, pad: bool) -> Grid:
        """Only Sheets omits trailing empty values. Reject truncated Excel data."""
        if (
            not isinstance(rows, list)
            or len(rows) > self.height
            or (not pad and len(rows) != self.height)
        ):
            raise ValueError("Invalid worksheet row count")
        result = []
        for row in rows:
            if not isinstance(row, list) or len(row) > self.width:
                raise ValueError("Invalid worksheet row")
            result.append(tuple(row) + (None,) * (self.width - len(row) if pad else 0))
        grid = tuple(result) + ((None,) * self.width,) * (self.height - len(rows))
        _check_grid(grid, self.width)
        return grid


def worksheet_request(
    request: Request, method: str, url: str, *, writing: bool, **kwargs: Any
) -> dict[str, Any]:
    """Send once and suppress response bodies, which can include private cell values."""
    try:
        response = request(method, url, sensitive=True, allow_redirects=False, **kwargs)
    except RemoteApiError as exc:
        status = exc.status_code
        if writing and (status is None or status >= 500 or status == 408):
            raise WorksheetWriteUnconfirmed(
                "Check the exact range before retrying"
            ) from exc
        raise
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code != 200 or not isinstance(data, dict):
        error = WorksheetWriteUnconfirmed if writing else RemoteApiError
        raise error("Unexpected worksheet response", status_code=response.status_code)
    return data
