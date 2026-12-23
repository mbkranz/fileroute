"""Microsoft Graph v1.0 worksheet ranges using delegated Files.ReadWrite."""

from dataclasses import dataclass, field
from typing import Any

from fileroute.clients._http import graph_segment

from fileroute.clients._worksheet import (
    DEFAULT_MAX_CELLS,
    Bounds,
    Request,
    worksheet_request,
)
from fileroute.exceptions import GraphApiError, WorksheetWriteUnconfirmed
from fileroute.tabular import Grid


@dataclass(frozen=True)
class GraphExcelClient:
    """Borrow the authenticated Graph operation from SharepointClient.excel."""

    _request: Request = field(repr=False)

    def worksheet(
        self,
        drive_id: str,
        item_id: str,
        worksheet_id: str,
        *,
        max_cells: int = DEFAULT_MAX_CELLS,
    ) -> "ExcelWorksheet":
        """Bind a drive, workbook item and worksheet ID without downloading the file."""
        return ExcelWorksheet(self._request, drive_id, item_id, worksheet_id, max_cells)


@dataclass(frozen=True)
class ExcelWorksheet:
    """A worksheet bound to one workbook item. Workbook edits are positional."""

    _request: Request = field(repr=False)
    drive_id: str
    item_id: str
    worksheet_id: str
    max_cells: int

    @property
    def _endpoint(self) -> str:
        drive, item, sheet = map(
            graph_segment, (self.drive_id, self.item_id, self.worksheet_id)
        )
        return f"https://graph.microsoft.com/v1.0/drives/{drive}/items/{item}/workbook/worksheets/{sheet}"

    def _range(
        self, address: str, bounds: Bounds, values: Grid | None = None
    ) -> dict[str, Any]:
        writing = values is not None
        if bounds.row + bounds.height > 1048576 or bounds.column + bounds.width > 16384:
            raise ValueError("Range outside Excel worksheet")
        data = worksheet_request(
            self._request,
            "PATCH" if writing else "GET",
            f"{self._endpoint}/range(address='{address.upper()}')",
            writing=writing,
            **({"json": {"values": values}} if writing else {}),
        )
        if (
            data.get("rowIndex"),
            data.get("columnIndex"),
            data.get("rowCount"),
            data.get("columnCount"),
        ) != (bounds.row, bounds.column, bounds.height, bounds.width):
            error = WorksheetWriteUnconfirmed if writing else GraphApiError
            raise error("Unexpected Excel range coordinates")
        return data

    def read_range(self, address: str) -> Grid:
        """Read calculated values, mapping Excel Empty to None and retaining error strings."""
        bounds = Bounds.parse(address, self.max_cells)
        data = self._range(address, bounds)
        try:
            rows = bounds.grid(data["values"], pad=False)
            types = bounds.grid(data["valueTypes"], pad=False)
        except (KeyError, TypeError, ValueError):
            raise GraphApiError("Invalid Excel range data") from None
        return tuple(
            tuple(
                None if kind == "Empty" else cell
                for cell, kind in zip(row, kinds, strict=True)
            )
            for row, kinds in zip(rows, types, strict=True)
        )

    def write_range(self, address: str, values: Grid) -> None:
        """Patch only values. Reject formula-like strings and implicit clearing."""
        bounds = Bounds.parse(address, self.max_cells)
        bounds.check_write(values)
        for row in values:
            for cell in row:
                if isinstance(cell, str) and (
                    cell.lstrip().startswith(("=", "+", "-", "@"))
                ):
                    raise ValueError(
                        "Excel requires nonempty text without formula prefixes"
                    )
        self._range(address, bounds, values)


__all__ = ["GraphExcelClient", "ExcelWorksheet"]
