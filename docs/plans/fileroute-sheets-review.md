# FileRoute implementation plan | Google Sheets and Microsoft Graph Excel

**Decision** — Give Google Sheets and Microsoft Graph Excel the same bounded worksheet interface. Keep SharePoint Lists as the sole record provider. Put reversible conversions for scalar data in `conversion.py` and common in-memory selection and filtering in `tabular.py`. Keep SQL optional.

This revision supersedes the earlier proposal to defer a tabular Protocol. Two concrete implementations now justify it. The shared interface is implemented. SQL, native extras and live tenant validation remain outside this change. No changes to existing file transfer behavior are required.

## 1. Preserve the existing boundaries

The baseline is [FileRoute PR #53 at 36b5f30](https://github.com/mbkranz/fileroute/tree/36b5f3006641ce777da9835968b2ea094a194323). This branch preserves that Lists implementation.

| Responsibility | Owner | Public behavior |
|---|---|---|
| Download, export or upload a file | Existing Drive and SharePoint clients, transfer.py | Existing URLs, formats, receipts and descriptors continue to work |
| Read or update named fields | [SharepointClient](https://github.com/mbkranz/fileroute/blob/36b5f3006641ce777da9835968b2ea094a194323/fileroute/clients/sharepoint.py#L372-L540) | Resolve list, discover columns, select IDs, read items, patch with observed ETag |
| Read or write rectangular values | clients/googlesheets.py and clients/graphexcel.py | A bound worksheet implements the shared Protocol |
| Define grid and table shapes, select and filter | tabular.py | Pure operations on immutable data, no network calls |
| Convert named records and tables | conversion.py | Explicit column order and missing-value policy |
| Query registered ranges using SQL | [Optional extension proposal](../ideas/fileroute-sql-idea.md) | Read-only consumer of the same Protocol and functions |

Follow [FileRoute's architecture](https://github.com/mbkranz/fileroute/blob/36b5f3006641ce777da9835968b2ea094a194323/docs/contributing.md#architecture) and the linked skill's [design principles](https://github.com/MKToronto/python-clean-architecture-codex/blob/main/.agents/skills/clean-architecture/references/design-principles.md) and [Adapter guidance](https://github.com/MKToronto/python-clean-architecture-codex/blob/main/.agents/skills/clean-architecture/references/patterns/adapter.md). Use structural typing for the common behavior. Keep HTTP, credentials and provider-specific syntax outside the data functions.

## 2. Bind one worksheet before reading it

A provider client resolves workbook and tab identity once. Its returned worksheet implements the Protocol. Callers supply coordinates relative to that tab. Neither the tab name nor the provider appears in query logic.

```python
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

Cell = str | int | float | bool | None
Row = tuple[Cell, ...]
Grid = tuple[Row, ...]

@dataclass(frozen=True)
class Table:
    columns: tuple[str, ...]
    rows: Grid

class TabularReader(Protocol):
    def read_range(self, address: str) -> Grid: ...

class Tabular(TabularReader, Protocol):
    def write_range(self, address: str, values: Grid) -> None: ...
```

The two concrete worksheet classes implement both methods without inheriting from the Protocol. A read-only view or test stub need only implement TabularReader. Static checks should assign each concrete worksheet to Tabular and pass each to the same consumer. A type alone cannot prove a user's permission to write.

- **Address** — Accept a single cell or bounded A1 rectangle such as B3 or B3:G40. Reject cross-tab strings, whole columns, multiple areas and invalid bounds. Apply a configurable cell limit before I/O, defaulting to 100,000 cells.
- **Read** — Return row-major computed values with exactly the requested dimensions. Pad omitted trailing rows and cells with None. Preserve zero, false, empty text where distinguishable, and physical gaps. Reject malformed excess data. Keep native date serials numeric unless the caller supplies a conversion. Document where an API collapses blanks or returns errors as strings.
- **Write** — Require an exact rectangular shape to prevent spill or Excel broadcasting. In the common path None skips a cell. Both adapters reject empty-string writes and all-skipped grids. Reserve clearing and formulas for explicit provider operations. Default to literal values. Reject ambiguous formula-like strings or unsupported coercions where literal handling cannot be guaranteed. Excel may apply workbook-specific number and date formatting. Use appropriately formatted cells for identifiers and verify the result. Never write a filtered table back to its original coordinates implicitly.
- **Outcome** — A successful return acknowledges the request. Raise a distinct uncertain-outcome error on a lost write response and reconcile before retrying. Neither interface promises a conditional row update. Keep any future native receipts or richer operations on concrete clients.

## 3. Map each implementation to its REST API

| Detail | Google Sheets | Microsoft Graph Excel |
|---|---|---|
| Example binding | `drive.sheets.worksheet(spreadsheet_id, sheet_id=0)` | `sp.excel.worksheet(drive_id, item_id, worksheet_id)` |
| Identity | Spreadsheet ID and numeric tab ID, including zero | Drive ID, workbook drive-item ID and worksheet ID |
| Range read | [batchGetByDataFilter](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets.values/batchGetByDataFilter) with ROWS and UNFORMATTED_VALUE | [GET worksheet range](https://learn.microsoft.com/en-us/graph/api/worksheet-range?view=graph-rest-1.0), consume values and valueTypes |
| Range write | [batchUpdateByDataFilter](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets.values/batchUpdateByDataFilter) with RAW | [PATCH range](https://learn.microsoft.com/en-us/graph/api/range-update?view=graph-rest-1.0) with values only |
| Native extras | Batch ranges, append, formula rendering, structural updates | Workbook sessions, Excel tables, formulas, formatting |

**Google.** Reuse [GoogleBaseClient's HTTP and token handling](https://github.com/mbkranz/fileroute/blob/36b5f3006641ce777da9835968b2ea094a194323/fileroute/clients/googledrive.py#L63-L195) through composition. Convert local A1 addresses to ID-based GridRange data filters. This avoids a metadata call and a race with tab renames. Preserve existing Drive export and permit Sheets-only credentials without a mandatory Drive lookup. Enable the Sheets API and verify actual granted scopes. See [identity](https://developers.google.com/workspace/sheets/api/guides/concepts) and [ValueRange semantics](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets.values).

**Microsoft.** Reuse Graph transport and delegated authentication. The documented range GET and PATCH both require delegated Files.ReadWrite. Application permissions are unsupported. Check credentials before attempting workbook calls and explain the supported login path. Keep app-only SharePoint file and list operations working. Validate access to a real workbook in the intended tenant before promising unattended operation. Encode worksheet IDs and addresses in the adapter. Inspect [range value types](https://learn.microsoft.com/en-us/graph/api/resources/workbookrange?view=graph-rest-1.0) to identify empty and error cells. For repeated operations consider a [workbook session](https://learn.microsoft.com/en-us/graph/api/workbook-createsession?view=graph-rest-1.0) with explicit persistence and cleanup. A session offers no per-row compare-and-swap guarantee.

Both clients borrow the creating client's session. Keep close ownership, refresh, redaction and provider-specific error classification intact. Avoid inheriting the [drive BaseClient](https://github.com/mbkranz/fileroute/blob/36b5f3006641ce777da9835968b2ea094a194323/fileroute/clients/base.py#L15-L79) for worksheet objects. No new file service enum, automatic URL switching, or generic record repository is needed.

## 4. Shared operations in tabular.py

| Function | Contract |
|---|---|
| `table_from_grid(grid, *, header_row=1)` | One-based header within the range. Require unique nonblank string labels and rectangular rows. Retain subsequent rows, including empty ones. |
| `select(table, columns)` | Project exact names in requested order. Reject empty, unknown or repeated names. |
| `filter_rows(table, predicate)` | Pass a read-only name-to-cell mapping per row. Preserve source order and duplicates. Keep schema on zero matches. |
| `where_eq(table, column, value)` | Convenience wrapper for exact equality. Validate the column even for an empty table. Distinguish booleans from numbers and match None only to None. |
| `slice_rows(table, *, offset=0, limit=None)` | Validate nonnegative arguments and preserve schema. Apply after filtering. |

Example consumer for either provider, with a bounded range whose first row contains labels.

```python
def pending(sheet: TabularReader) -> Table:
    table = table_from_grid(sheet.read_range("A1:D200"))
    matches = where_eq(table, "Status", "Pending")
    return select(matches, ("Request ID", "Owner"))

google = drive.sheets.worksheet(spreadsheet_id, sheet_id=0)
excel = sp.excel.worksheet(drive_id, item_id, worksheet_id)
google_requests = pending(google)
excel_requests = pending(excel)
```

Each call reads one bounded data range after binding. Selection and filtering consume local data. Avoid workbook AutoFilter or changes to shared views. Add remote optimization only after measuring network cost and demonstrating identical results.

## 5. Bidirectional conversion in conversion.py

```python
def records_to_table(
    records: Sequence[Mapping[str, Cell]], *, columns: Sequence[str]
) -> Table: ...

def table_to_records(table: Table) -> list[dict[str, Cell]]: ...
```

Use explicit columns even for zero records. Default to strict field matching so missing or unexpected fields cannot disappear silently. Project a larger input explicitly before calling. Preserve None, empty text, false, zero, duplicates and order. Reject nested values until the caller supplies a scalar mapping. Include both functions in the public exports. Keep document conversion dependencies out of the execution path and avoid a circular import from tabular.py back into conversion.py.

For SharePoint, map internal field names to chosen labels first. Pass only the selected scalar fields. Keep item IDs, ETags, creator and lookup metadata with the original observation unless explicitly projected. Never reconstruct an update token from a table.

```python
records = [{"ID": "001", "Approved": False}, {"ID": "002", "Approved": None}]
table = records_to_table(records, columns=("ID", "Approved"))
assert table_to_records(table) == records
assert records_to_table(table_to_records(table), columns=table.columns) == table
```

These invariants cover the supported in-memory scalar domain. Empty record lists need explicit columns to recover schema. Provider round trips may lose formulas, formatting and type metadata. The [existing RequestList caller](https://github.com/mbkranz/ppsc-calculations-gov/blob/main/src/ppsc_calculations_gov/io/sharepoint.py#L30-L79) should retain its conditional patch and identity verification. A worksheet key lookup followed by a write remains vulnerable to an intervening sort.

## 6. Implementation and acceptance gates

The test suite exercises provider responses with injected sessions. Live validation below requires disposable documents and authorized accounts before production use.

1. **Prove access first.** With disposable documents, read and update one cell on each provider. Confirm delegated Microsoft access and a clear app-only error. Verify the neighboring formula stays intact.
2. **Build the shared core.** Add the Protocols, Table, pure functions and conversions. Test both round trips, empty schemas, ragged input, duplicate labels, projected order, boolean equality and zero matches.
3. **Implement both adapters.** Parameterize the same contract tests over Google and Graph fixtures. Verify address encoding, padding, offset ranges, skip behavior, rejected shape mismatches before I/O, and uncertain writes. Test session cleanup and auth refresh independently.
4. **Verify compatibility.** Existing Drive export, SharePoint file transfers, exact column discovery and If-Match checks must still pass. Confirm by static typing that the example runs unchanged with both worksheets. Document credential setup and what each write proves.
5. **Evaluate the optional query package** against the [SQL experiment](../ideas/fileroute-sql-idea.md). Keep SQL dependencies and query syntax outside core. Add CLI or descriptor syntax only for a demonstrated workflow.
