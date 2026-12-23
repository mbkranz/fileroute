import pytest

from fileroute.conversion import records_to_table, table_to_records
from fileroute.tabular import (
    Table,
    filter_rows,
    select,
    slice_rows,
    table_from_grid,
    where_eq,
)


@pytest.mark.parametrize(
    "records",
    [[], [{"id": "001", "value": v} for v in (0, False, "", None, 1.5, False)]],
)
def test_record_round_trip(records):
    table = records_to_table(records, columns=("value", "id"))
    assert table.columns == ("value", "id")
    assert table_to_records(table) == records
    assert records_to_table(table_to_records(table), columns=table.columns) == table


@pytest.mark.parametrize(
    "record", [{}, {"id": 1, "extra": 2}, {"id": {"nested": 3}}, {"id": float("nan")}]
)
def test_conversion_rejects_lossy_records(record):
    with pytest.raises((ValueError, TypeError)):
        records_to_table([record], columns=["id"])


@pytest.mark.parametrize(
    "grid", [(), ((None,),), ((" ",),), (("x", "x"),), (("x",), (1, 2))]
)
def test_invalid_grid(grid):
    with pytest.raises(ValueError):
        table_from_grid(grid)


def test_local_operations_preserve_order_and_empty_schema():
    table = table_from_grid(
        (
            ("report", None),
            ("id", "v"),
            ("a", False),
            ("b", 0),
            ("c", None),
            ("a", False),
        ),
        header_row=2,
    )
    assert where_eq(table, "v", False).rows == (("a", False), ("a", False))
    assert where_eq(table, "v", 0).rows == (("b", 0),)
    assert where_eq(table, "v", None).rows == (("c", None),)
    result = select(filter_rows(table, lambda row: row["id"] != "a"), ["v", "id"])
    assert slice_rows(result, offset=1, limit=1).rows == ((None, "c"),)
    empty = slice_rows(table, limit=0)
    assert empty == Table(table.columns, ())
    with pytest.raises(KeyError):
        where_eq(empty, "absent", 1)
    with pytest.raises(ValueError):
        select(empty, ["v", "v"])
    with pytest.raises(ValueError):
        slice_rows(table, offset=-1)
