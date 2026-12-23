"""Google Sheets v4 values via ID-based data filters, independent of Drive export."""

from dataclasses import dataclass, field
import json
import re

from fileroute.clients._worksheet import (
    DEFAULT_MAX_CELLS,
    Bounds,
    Request,
    worksheet_request,
)
from fileroute.exceptions import GoogleApiError, WorksheetWriteUnconfirmed
from fileroute.tabular import Grid, _check_grid


def _literal(cell: dict) -> str | None:
    if cell == {}:
        return None
    if set(cell) != {"userEnteredValue"}:
        raise ValueError
    value = cell["userEnteredValue"]
    if set(value) != {"stringValue"} or not isinstance(value["stringValue"], str):
        raise ValueError
    return value["stringValue"]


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

    def _grid_range(self, bounds: Bounds) -> dict[str, int]:
        # GridRange ends are exclusive. Sheet names and tab order are irrelevant.
        return {
            "sheetId": self.sheet_id,
            "startRowIndex": bounds.row,
            "endRowIndex": bounds.row + bounds.height,
            "startColumnIndex": bounds.column,
            "endColumnIndex": bounds.column + bounds.width,
        }

    @property
    def _url(self) -> str:
        return f"https://sheets.googleapis.com/v4/spreadsheets/{self.spreadsheet_id}"

    def read_literal_grid(self, address: str, *, title: str) -> Grid:
        """Read a dedicated, visible, text-only sheet of exactly the specified shape.

        Inspect entered values rather than formula results. Reject other tabs,
        merged or hidden data, notes and rich content that a value write cannot clear.
        """
        bounds = Bounds.parse(address, self.max_cells)
        if bounds.row or bounds.column or not title:
            raise ValueError("Expected a named whole sheet starting at A1")
        fields = (
            "spreadsheetId,sheets(properties(sheetId,title,sheetType,hidden,"
            "gridProperties(rowCount,columnCount)),merges,basicFilter,"
            "data(startRow,startColumn,rowMetadata(hiddenByUser,hiddenByFilter),"
            "columnMetadata(hiddenByUser,hiddenByFilter),"
            "rowData(values(userEnteredValue,note,textFormatRuns,chipRuns))))"
        )
        data = worksheet_request(
            self._request, "GET", self._url, writing=False, params={"fields": fields}
        )
        try:
            (sheet,) = data["sheets"]
            props = sheet["properties"]
            shape = props["gridProperties"]
            if (
                data["spreadsheetId"] != self.spreadsheet_id
                or props["sheetId"] != self.sheet_id
                or props["title"] != title
                or props["sheetType"] != "GRID"
                or props.get("hidden")
                or (shape["rowCount"], shape["columnCount"])
                != (bounds.height, bounds.width)
                or sheet.get("merges")
                or "basicFilter" in sheet
            ):
                raise ValueError
            (block,) = sheet["data"]
            if block.get("startRow", 0) or block.get("startColumn", 0):
                raise ValueError
            for axis in ("rowMetadata", "columnMetadata"):
                if any(
                    item.get("hiddenByUser") or item.get("hiddenByFilter")
                    for item in block.get(axis, [])
                ):
                    raise ValueError
            rows = [
                [_literal(cell) for cell in row.get("values", [])]
                for row in block.get("rowData", [])
            ]
            return bounds.grid(rows, pad=True)
        except (KeyError, AttributeError, TypeError, ValueError):
            raise GoogleApiError(
                "Expected one visible, unfiltered text grid with the approved identity and dimensions"
            ) from None

    def replace_grid(self, address: str, values: Grid) -> None:
        """Atomically replace a managed text rectangle, clearing None and trailing rows.

        Requires exclusive access. No revision precondition is available. Inspect
        the target before replacement and read it back even after an uncertain reply.
        """
        bounds = Bounds.parse(address, self.max_cells)
        if not 0 < len(values) <= bounds.height:
            raise ValueError("Replacement rows must fit the managed range")
        _check_grid(values, bounds.width)
        rows = []
        for row in values:
            cells = []
            for value in row:
                if value is None:
                    cells.append({})
                elif isinstance(value, str) and value:
                    cells.append({"userEnteredValue": {"stringValue": value}})
                else:
                    raise ValueError("Expected nonempty literal text or None to clear")
            rows.append({"values": cells})
        # With a range (not a starting cell), UpdateCells clears uncovered fields.
        update = {
            "range": self._grid_range(bounds),
            "fields": "userEnteredValue",
            "rows": rows,
        }
        body = json.dumps({"requests": [{"updateCells": update}]}).encode()
        if len(body) > 2_000_000:
            raise ValueError("Replacement exceeds the 2 MB single-request budget")
        result = worksheet_request(
            self._request,
            "POST",
            self._url + ":batchUpdate",
            writing=True,
            headers={"Content-Type": "application/json"},
            data=body,
        )
        if result.get("spreadsheetId") != self.spreadsheet_id or result.get(
            "replies"
        ) != [{}]:
            raise WorksheetWriteUnconfirmed(
                "Unexpected Sheets replacement acknowledgement"
            )

    def read_range(self, address: str) -> Grid:
        """Read unformatted values with date serials and pad omitted trailing cells."""
        bounds = Bounds.parse(address, self.max_cells)
        filters = [{"gridRange": self._grid_range(bounds)}]
        data = worksheet_request(
            self._request,
            "POST",
            self._url + "/values:batchGetByDataFilter",
            writing=False,
            json={
                "dataFilters": filters,
                "majorDimension": "ROWS",
                "valueRenderOption": "UNFORMATTED_VALUE",
            },
        )
        try:
            (match,) = data["valueRanges"]
            result = match["valueRange"]
            # A response to this single filter cannot describe another tab or area.
            if match.get("dataFilters", filters) != filters:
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
        data_filter = {"gridRange": self._grid_range(bounds)}
        data = worksheet_request(
            self._request,
            "POST",
            self._url + "/values:batchUpdateByDataFilter",
            writing=True,
            json={
                "valueInputOption": "RAW",
                "data": [
                    {
                        "dataFilter": data_filter,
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
            or replies[0].get("dataFilter", data_filter) != data_filter
        ):
            raise WorksheetWriteUnconfirmed("Missing Sheets range acknowledgement")


__all__ = ["GoogleSheetsClient", "GoogleWorksheet"]
