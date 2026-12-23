"""Google Sheets v4 values via ID-based data filters, independent of Drive export."""

from dataclasses import dataclass, field
import re

from fileroute.clients._worksheet import (
    DEFAULT_MAX_CELLS,
    Bounds,
    Request,
    worksheet_request,
)
from fileroute.exceptions import GoogleApiError, WorksheetWriteUnconfirmed
from fileroute.tabular import Grid


@dataclass(frozen=True)
class GoogleSheetsClient:
    """Borrow the authenticated HTTP operation from GoogleDriveClient.sheets."""

    _request: Request = field(repr=False)

    def worksheet(
        self, spreadsheet_id: str, sheet_id: int, *, max_cells: int = DEFAULT_MAX_CELLS
    ) -> "GoogleWorksheet":
        """Bind the spreadsheet ID and numeric tab ID (gid), including zero."""
        if not re.fullmatch(r"[A-Za-z0-9_-]+", spreadsheet_id):
            raise ValueError("Invalid spreadsheet ID")
        if type(sheet_id) is not int or sheet_id < 0:
            raise ValueError("Expected a nonnegative numeric sheet ID")
        return GoogleWorksheet(self._request, spreadsheet_id, sheet_id, max_cells)


@dataclass(frozen=True)
class GoogleWorksheet:
    """A tab bound by identity even when a user changes its title."""

    _request: Request = field(repr=False)
    spreadsheet_id: str
    sheet_id: int
    max_cells: int

    def _filter(self, bounds: Bounds) -> dict[str, dict[str, int]]:
        # GridRange ends are exclusive. Sheet names and tab order are irrelevant.
        return {
            "gridRange": {
                "sheetId": self.sheet_id,
                "startRowIndex": bounds.row,
                "endRowIndex": bounds.row + bounds.height,
                "startColumnIndex": bounds.column,
                "endColumnIndex": bounds.column + bounds.width,
            }
        }

    @property
    def _url(self) -> str:
        return f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}/values"

    def read_range(self, address: str) -> Grid:
        """Read unformatted values with date serials and pad omitted trailing cells."""
        bounds = Bounds.parse(address, self.max_cells)
        data = worksheet_request(
            self._request,
            "POST",
            self._url + ":batchGetByDataFilter",
            writing=False,
            json={
                "dataFilters": [self._filter(bounds)],
                "majorDimension": "ROWS",
                "valueRenderOption": "UNFORMATTED_VALUE",
            },
        )
        try:
            (match,) = data["valueRanges"]
            result = match["valueRange"]
            # A response to this single filter cannot describe another tab or area.
            if "dataFilters" in match and match["dataFilters"] != [
                self._filter(bounds)
            ]:
                raise ValueError
            if (
                data["spreadsheetId"] != self.spreadsheet_id
                or result.get("majorDimension", "ROWS") != "ROWS"
            ):
                raise ValueError
            return bounds.grid(result.get("values", []), pad=True)
        except (KeyError, AttributeError, ValueError, TypeError):
            raise GoogleApiError("Invalid Sheets value range") from None

    def write_range(self, address: str, values: Grid) -> None:
        """Write RAW literals using one GridRange. None skips a cell."""
        bounds = Bounds.parse(address, self.max_cells)
        bounds.check_write(values)
        data = worksheet_request(
            self._request,
            "POST",
            self._url + ":batchUpdateByDataFilter",
            writing=True,
            json={
                "valueInputOption": "RAW",
                "data": [
                    {
                        "dataFilter": self._filter(bounds),
                        "majorDimension": "ROWS",
                        "values": values,
                    }
                ],
            },
        )
        replies = data.get("responses")
        if (
            data.get("spreadsheetId") != self.spreadsheet_id
            or not isinstance(replies, list)
            or len(replies) != 1
            or not isinstance(replies[0], dict)
            or not replies[0].get("updatedRange")
            or (
                "dataFilter" in replies[0]
                and replies[0]["dataFilter"] != self._filter(bounds)
            )
        ):
            raise WorksheetWriteUnconfirmed("Missing Sheets range acknowledgement")


__all__ = ["GoogleSheetsClient", "GoogleWorksheet"]
