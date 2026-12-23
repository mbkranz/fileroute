"""Bounded worksheet access and pure operations on named, ordered rows."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from typing import Protocol

Cell = str | int | float | bool | None
Row = tuple[Cell, ...]
Grid = tuple[Row, ...]


class TabularReader(Protocol):
    """A single bound worksheet. Addresses are local, bounded A1 rectangles."""

    def read_range(self, address: str) -> Grid:
        """Return row-major computed values with blanks padded to the requested size."""
        ...


class Tabular(TabularReader, Protocol):
    """Writable worksheet with positional updates and no record version checks."""

    def write_range(self, address: str, values: Grid) -> None:
        """Write an exact rectangle, skipping None cells. Reconcile uncertain writes."""
        ...


def _check_grid(rows: Grid, width: int) -> None:
    if not isinstance(rows, tuple):
        raise TypeError("Expected a tuple of rows")
    for row in rows:
        if not isinstance(row, tuple) or len(row) != width:
            raise ValueError(
                "Expected rectangular tuple rows matching the column count"
            )
        for value in row:
            if value is not None and type(value) not in (str, int, float, bool):
                raise TypeError("Expected scalar cell values")
            if isinstance(value, float) and not isfinite(value):
                raise ValueError("Expected finite numbers")


@dataclass(frozen=True)
class Table:
    """Immutable scalar rows with unique, ordered, case-sensitive labels."""

    columns: tuple[str, ...]
    rows: Grid

    def __post_init__(self) -> None:
        if (
            not isinstance(self.columns, tuple)
            or not self.columns
            or any(
                not isinstance(name, str) or not name.strip() for name in self.columns
            )
        ):
            raise ValueError("Expected a tuple of nonblank column names")
        if len(set(self.columns)) != len(self.columns):
            raise ValueError("Duplicate column names")
        _check_grid(self.rows, len(self.columns))


def table_from_grid(grid: Grid, *, header_row: int = 1) -> Table:
    """Use the one-based header within a range, retaining every subsequent row."""
    if type(header_row) is not int or not 1 <= header_row <= len(grid):
        raise ValueError("Header row outside the grid")
    header = grid[header_row - 1]
    _check_grid(grid[:header_row], len(header))
    columns = tuple(name for name in header if isinstance(name, str))
    if len(columns) != len(header):
        raise ValueError("Expected text headers")
    return Table(columns, grid[header_row:])


def select(table: Table, columns: Sequence[str]) -> Table:
    """Project exact column names in the requested order."""
    if isinstance(columns, str):
        raise TypeError("Pass a sequence of column names")
    names = tuple(columns)
    positions = {name: i for i, name in enumerate(table.columns)}
    indices = tuple(positions[name] for name in names)
    return Table(names, tuple(tuple(row[i] for i in indices) for row in table.rows))


def filter_rows(table: Table, predicate: Callable[[Mapping[str, Cell]], bool]) -> Table:
    """Apply a local predicate to each read-only record, preserving order and duplicates."""
    return Table(
        table.columns,
        tuple(
            row
            for row in table.rows
            if predicate(MappingProxyType(dict(zip(table.columns, row, strict=True))))
        ),
    )


def where_eq(table: Table, column: str, value: Cell) -> Table:
    """Match scalar values, keeping booleans distinct from numeric zero and one."""
    if column not in table.columns:
        raise KeyError(column)
    return filter_rows(
        table,
        lambda row: (
            isinstance(row[column], bool) == isinstance(value, bool)
            and row[column] == value
        ),
    )


def slice_rows(table: Table, *, offset: int = 0, limit: int | None = None) -> Table:
    """Return a zero-based window without changing the schema."""
    if (
        type(offset) is not int
        or offset < 0
        or (limit is not None and (type(limit) is not int or limit < 0))
    ):
        raise ValueError("Expected nonnegative integer offset and limit")
    return Table(
        table.columns, table.rows[offset : None if limit is None else offset + limit]
    )


__all__ = [
    "Cell",
    "Row",
    "Grid",
    "Table",
    "TabularReader",
    "Tabular",
    "table_from_grid",
    "select",
    "filter_rows",
    "where_eq",
    "slice_rows",
]
