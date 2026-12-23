# Idea | Query Google Sheets and Microsoft Graph Excel with SQL

**Recommendation** — Prototype a small optional `fileroute-sql` package only if callers need SQL text as a portable interface. For ordinary Python filtering use the [core tabular functions](../plans/fileroute-sheets-review.md). For analytical joins over already fetched data, try DuckDB directly before building a SQL compiler.

## What already exists

| Approach | What it already does | Fit for FileRoute |
|---|---|---|
| CData ODBC drivers for [Excel Online](https://cdn.cdata.com/help/FXK/odbc/default.htm) and [Google Sheets](https://cdn.cdata.com/help/RLK/odbc/default.htm) | Commercial SQL connectivity for both services. Its [Excel Online query processing](https://cdn.cdata.com/help/FXJ/rcmd/pg_advancedqueryproc.htm) describes dividing work between source and client. | Closest buy option when BI tools or existing database clients need drivers. Evaluate licensing, installation and identity management before building a replacement. |
| [Shillelagh](https://shillelagh.readthedocs.io/en/stable/adapters.html) | Python SQL access to Google Sheets via virtual tables, including private sheets with credentials. | Good precedent for adapters. The reviewed catalog did not establish an equivalent live Microsoft Graph workbook adapter. Investigate a custom adapter if SQLite interoperability is a requirement. |
| DuckDB [gsheets](https://duckdb.org/community_extensions/extensions/gsheets) and [excel](https://duckdb.org/docs/stable/core_extensions/excel) | Community extension for Google Sheets and a separate Excel extension for XLSX files. | Strong for local analytics. Reading an XLSX file takes a different route from reading live Graph ranges. FileRoute could provide both ranges as local tables and let DuckDB execute joins. |
| [Google Visualization Query Language](https://developers.google.com/chart/interactive/docs/querylanguage) | SQL-like queries over Google spreadsheet data, using column IDs. | Useful Google-specific option, with separate syntax and access behavior. No corresponding Graph implementation established. |
| [SQLGlot](https://sqlglot.com/sqlglot) and its [Python executor](https://sqlglot.com/sqlglot/executor) | SQL parsing, expression trees, dialect translation and in-memory execution. | A candidate parser for a deliberately small grammar. Its executor is also worth testing on fixtures. Neither component supplies provider access, consistent snapshots or an authorization boundary. |

**Finding.** SQL over spreadsheets is an established product category. The narrower opportunity is to reuse FileRoute's authenticated, bounded reads across both APIs with the same column names and filtering rules. This review found no verified drop-in package offering that exact FileRoute contract. The comparison is documentation-based. No drivers were installed or benchmarked.

## A useful first query

Register two explicit, authorized ranges outside SQL. Each binding holds a TabularReader, an address, a header row and an optional column type policy. SQL may reference only these aliases. The following is proposed syntax.

```python
sources = {
    "google_requests": Source(google_sheet, "A1:F500", header_row=1),
    "excel_requests": Source(excel_sheet, "B3:G502", header_row=1),
}
result = query(
    'SELECT "Request ID", "Owner" FROM excel_requests '
    'WHERE "Status" = \'Pending\' LIMIT 25',
    sources=sources,
)
```

Changing the alias to google_requests should produce identical results for equivalent input. The header row is relative to each range. The example returns a FileRoute Table, which callers can pass to table_to_records. The query reads only the referenced source. An alias change selects a different authorized dataset without changing the query implementation.

## Proposed execution path

1. Parse the entire input with SQLGlot using one documented dialect. Accept one SELECT statement and validate every syntax node before fetching data. Reject anything outside the supported grammar.
2. Resolve one registered alias and enforce its cell budget. Read the bounded grid with TabularReader. Validate unique headers and types. Check column access for predicates as well as outputs.
3. Evaluate the filter with filter_rows, project with select and apply slice_rows. Preserve source order in the initial subset. The sample needs Status even though it is absent from the result.
4. Return the Table. Report the alias, requested range, cells fetched and rows returned separately from the data. Keep tokens, field contents and sensitive predicates out of logs.

Start with explicit named columns, a single FROM, equality against typed literals, AND, IS NULL, IS NOT NULL and a nonnegative LIMIT. Use exact quoted labels and reject ambiguous identifiers. SQL equality with NULL evaluates to unknown. Keep only true matches. Never translate `= NULL` into the core helper's Python None comparison. Reject implicit date conversions and mixed-type comparisons until their semantics are tested.

**Execution is local.** Neither documented range API accepts arbitrary SQL. LIMIT bounds output rows and may still require scanning the full registered range. Avoid writing filters into a user's workbook. Never describe two sequential provider reads as one transactional snapshot.

## When DuckDB is the better option

If the first actual request involves this query, skip a custom join engine.

```sql
SELECT g."Request ID", e."Owner"
FROM google_requests AS g
JOIN excel_requests AS e ON e."Request ID" = g."Request ID"
WHERE g."Status" = 'Pending'
```

Fetch each approved range once, preserve text IDs such as 001, register typed snapshots in an isolated in-memory DuckDB connection and let DuckDB handle joins, aggregation and sorting. Define explicit types for empty or all-null columns. Record read times and warn about cross-source drift. SQLGlot can validate a restricted input language when needed. For trusted developer-authored SQL, direct DuckDB execution may be enough.

## Boundaries and decision test

- Keep the extension a separate dependency importing FileRoute in one direction. Core imports neither SQLGlot nor DuckDB.
- Start read-only. Reject mutation, file paths, URLs, table functions, external scans, nested queries, multiple statements and unregistered aliases before network access. Disable external access and extension loading for an embedded engine. Parser validation alone cannot sandbox arbitrary SQL. Use isolation and resource limits for untrusted callers.
- Preserve provider permissions. In particular, even a SELECT over Graph uses a [range GET requiring delegated Files.ReadWrite](https://learn.microsoft.com/en-us/graph/api/worksheet-range?view=graph-rest-1.0). A read-only query interface does not reduce OAuth permissions.
- Compare three prototypes on the same fixtures and disposable live ranges. Use the Python helpers as a baseline, SQLGlot plus helpers for portable filtering, and DuckDB over fetched tables for joins. Measure provider calls, transferred cells, time, memory and dependency cost. Include duplicate headers, blanks, false, zero, leading zeros, no matches and rejected statements.
- **Ship the SQLGlot layer** if a real workflow needs saved SQL across providers, the supported subset agrees with reference results, invalid queries perform no unauthorized reads, and equivalent queries add no provider calls. **Choose DuckDB** when analytics dominate. **Keep only Python helpers** when SQL adds no user-facing capability.
