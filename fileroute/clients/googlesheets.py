"""Google Sheets v4 values via ID-based data filters, independent of Drive export."""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
import json
import re

from fileroute.clients._worksheet import (
    DEFAULT_MAX_CELLS,
    Bounds,
    Request,
    worksheet_request,
)
from fileroute.exceptions import (
    GoogleApiError,
    RemoteApiError,
    WorksheetWriteUnconfirmed,
)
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


SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


def _spreadsheet_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid spreadsheet ID")
    return value


@dataclass(frozen=True)
class GoogleSheetsClient:
    """Borrow the authenticated HTTP operation from GoogleDriveClient.sheets."""

    _request: Request = field(repr=False)

    def worksheet(
        self, spreadsheet_id: str, sheet_id: int, *, max_cells: int = DEFAULT_MAX_CELLS
    ) -> "GoogleWorksheet":
        """Bind the spreadsheet ID and numeric tab ID (gid), including zero."""
        _spreadsheet_id(spreadsheet_id)
        if type(sheet_id) is not int or sheet_id < 0:
            raise ValueError("Expected a nonnegative numeric sheet ID")
        return GoogleWorksheet(self._request, spreadsheet_id, sheet_id, max_cells)

    def get(
        self,
        spreadsheet_id: str,
        *,
        fields: str,
        ranges: tuple[str, ...] = (),
        include_grid_data: bool = False,
    ) -> dict:
        """Read only the named spreadsheet fields; grid data only for explicit ranges."""
        _spreadsheet_id(spreadsheet_id)
        if not fields or not isinstance(fields, str):
            raise ValueError("Name the spreadsheet fields to read")
        if include_grid_data and not ranges:
            raise ValueError("Grid data requires explicit ranges")
        params = [("fields", fields), *(("ranges", r) for r in ranges)]
        if include_grid_data:
            params.append(("includeGridData", "true"))
        data = worksheet_request(
            self._request,
            "GET",
            f"{SHEETS_API}/{spreadsheet_id}",
            writing=False,
            params=params,
        )
        if data.get("spreadsheetId", spreadsheet_id) != spreadsheet_id:
            raise GoogleApiError("Sheets returned another spreadsheet")
        return data

    def batch_update(self, spreadsheet_id: str, requests: list[dict]) -> dict:
        """Send one atomic batch once. Reconcile WorksheetWriteUnconfirmed by reading."""
        _spreadsheet_id(spreadsheet_id)
        if not isinstance(requests, list) or not requests:
            raise ValueError("Send at least one Sheets request")
        data = worksheet_request(
            self._request,
            "POST",
            f"{SHEETS_API}/{spreadsheet_id}:batchUpdate",
            writing=True,
            json={"requests": requests},
        )
        replies = data.get("replies", [])
        if (
            data.get("spreadsheetId") != spreadsheet_id
            or not isinstance(replies, list)
            or len(replies) > len(requests)
        ):
            raise WorksheetWriteUnconfirmed("Missing Sheets batch acknowledgement")
        return data

    def create(self, title: str, sheet_titles: tuple[str, ...] = ()) -> dict:
        """Create one spreadsheet once. Never retried: a retry could create a second file."""
        if not isinstance(title, str) or not title.strip():
            raise ValueError("Spreadsheet title is required")
        if any(not isinstance(t, str) or not t.strip() for t in sheet_titles):
            raise ValueError("Sheet titles must be nonempty")
        if len(set(sheet_titles)) != len(sheet_titles):
            raise ValueError("Sheet titles must be distinct")
        body: dict = {"properties": {"title": title}}
        if sheet_titles:
            body["sheets"] = [{"properties": {"title": t}} for t in sheet_titles]
        data = worksheet_request(
            self._request, "POST", SHEETS_API, writing=True, json=body
        )
        try:
            _spreadsheet_id(data["spreadsheetId"])
            if not str(data["spreadsheetUrl"]).startswith("https://docs.google.com/"):
                raise ValueError
        except (KeyError, ValueError):
            raise WorksheetWriteUnconfirmed(
                "Missing created spreadsheet identity. Search Drive before retrying"
            ) from None
        return data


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
        return f"{SHEETS_API}/{self.spreadsheet_id}"

    def _managed_tab(self, tabs: list[dict], expected: dict[int, str]) -> dict:
        """Match the complete visible tab inventory independently of tab order."""
        if len(tabs) != len(expected):
            raise ValueError
        by_id = {}
        for tab in tabs:
            props = tab["properties"]
            key = props["sheetId"]
            if (
                type(key) is not int
                or key in by_id
                or props["sheetType"] != "GRID"
                or props.get("hidden")
                or props["title"] != expected[key]
            ):
                raise ValueError
            by_id[key] = tab
        return by_id[self.sheet_id]

    def read_literal_grid(
        self, address: str, *, title: str, companion: tuple[int, str] | None = None
    ) -> Grid:
        """Read a dedicated, visible, text-only sheet of exactly the specified shape.

        Require exactly the managed tab and, if specified, one visible companion
        identified by (sheet ID, title). Only the managed grid is interpreted.
        Reject formulas, merged or hidden data, notes and rich content there.
        """
        bounds = Bounds.parse(address, self.max_cells)
        if bounds.row or bounds.column or not title:
            raise ValueError("Expected a named whole sheet starting at A1")
        expected = {self.sheet_id: title}
        if companion is not None:
            key, name = companion
            if (
                type(key) is not int
                or key < 0
                or key in expected
                or not isinstance(name, str)
                or not name.strip()
                or name == title
            ):
                raise ValueError("Expected a distinct companion tab ID and title")
            expected[key] = name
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
            sheet = self._managed_tab(data["sheets"], expected)
            shape = sheet["properties"]["gridProperties"]
            if (
                data["spreadsheetId"] != self.spreadsheet_id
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
                "Check visible tab identities, managed grid dimensions and literal text"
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

    def refresh_literal_grid(
        self,
        address: str,
        values: Grid,
        *,
        title: str,
        confirm: Callable[[], None],
        companion: tuple[int, str] | None = None,
    ) -> bool:
        """Refresh an exclusively managed text grid and verify all values and blanks.

        Run confirm after inspection, including on unchanged grids. Return True
        when a replacement was attempted and verified. Never replay a lost write.
        """
        read = partial(
            self.read_literal_grid, address, title=title, companion=companion
        )
        if not values:
            raise ValueError("Expected at least one replacement row")
        current = read()
        expected = values + ((None,) * len(current[0]),) * (len(current) - len(values))
        confirm()
        if current == expected:
            return False
        try:
            self.replace_grid(address, values)
        except WorksheetWriteUnconfirmed:
            pass  # Reconcile the single request at its original destination.
        try:
            actual = read()
        except (RemoteApiError, ValueError) as exc:
            raise WorksheetWriteUnconfirmed(
                "Could not verify the replacement grid"
            ) from exc
        if actual != expected:
            raise WorksheetWriteUnconfirmed("Replacement grid differs on readback")
        return True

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
