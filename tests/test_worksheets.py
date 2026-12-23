from typing import Any
from google.oauth2.credentials import Credentials
from unittest.mock import Mock

import pytest
import requests

from fileroute.auth.microsoft import MicrosoftAuth
from fileroute.clients.googledrive import GoogleDriveClient
from fileroute.clients.sharepoint import SharepointClient
from fileroute.exceptions import (
    GraphAuthError,
    RemoteApiError,
    WorksheetWriteUnconfirmed,
)
from fileroute.tabular import Tabular, TabularReader, select, table_from_grid, where_eq


@pytest.fixture(params=["sheets", "excel"])
def provider(request):
    session = Mock(spec=requests.Session)
    session.request.return_value = Mock(status_code=200, ok=True)
    client: GoogleDriveClient | SharepointClient
    if request.param == "sheets":
        client = GoogleDriveClient(
            credentials=Credentials(token="test"), session=session
        )
        sheet: Tabular = client.sheets.worksheet("book", 0, max_cells=12)
    else:
        client = SharepointClient(access_token="test", session=session)
        sheet = client.excel.worksheet("drive", "item", "{sheet}", max_cells=12)
    with client:
        yield request.param, sheet, session.request
    session.close.assert_not_called()


def excel_range():
    return {"rowIndex": 2, "columnIndex": 26, "rowCount": 4, "columnCount": 3}


def pending(sheet: TabularReader):
    table = table_from_grid(sheet.read_range("AA3:AC6"))
    return select(where_eq(table, "Status", "Pending"), ["ID", "Count"])


def test_same_consumer_for_both_providers(provider):
    kind, sheet, request = provider
    reply: dict[str, Any]
    data: list[list[object]] = [
        ["ID", "Status", "Count"],
        ["001", "Pending", 0],
        ["002", "Pending"],
    ]
    if kind == "sheets":
        reply = {
            "spreadsheetId": "book",
            "valueRanges": [{"valueRange": {"values": data}}],
        }
    else:
        reply = {
            **excel_range(),
            "values": [*data[:2], [*data[2], ""], ["", "", ""]],
            "valueTypes": [
                ["String"] * 3,
                ["String", "String", "Integer"],
                ["String", "String", "Empty"],
                ["Empty"] * 3,
            ],
        }
    request.return_value.json.return_value = reply
    assert pending(sheet).rows == (("001", 0), ("002", None))
    request.assert_called_once()
    args, kwargs = request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer test"
    assert kwargs["allow_redirects"] is False
    if kind == "sheets":
        assert (
            kwargs["url"]
            == "https://sheets.googleapis.com/v4/spreadsheets/book/values:batchGetByDataFilter"
        )
        assert kwargs["json"]["dataFilters"] == [
            {
                "gridRange": {
                    "sheetId": 0,
                    "startRowIndex": 2,
                    "endRowIndex": 6,
                    "startColumnIndex": 26,
                    "endColumnIndex": 29,
                }
            }
        ]
    else:
        assert args == (
            "GET",
            "https://graph.microsoft.com/v1.0/drives/drive/items/item/workbook/worksheets/%7Bsheet%7D/range(address='AA3:AC6')",
        )


def test_write_preserves_skips(provider):
    kind, sheet, request = provider
    values = ((False, None, 0),) * 4
    request.return_value.json.return_value = (
        {"spreadsheetId": "book", "responses": [{"updatedRange": "Tab!AA3:AC6"}]}
        if kind == "sheets"
        else excel_range()
    )
    sheet.write_range("aa3:ac6", values)
    request.assert_called_once()
    args, kwargs = request.call_args
    if kind == "sheets":
        assert kwargs["url"].endswith("values:batchUpdateByDataFilter")
        assert kwargs["json"]["valueInputOption"] == "RAW"
        assert kwargs["json"]["data"][0]["values"] == values
    else:
        assert args[0] == "PATCH"
        assert kwargs["json"] == {"values": values}


def test_invalid_addresses_and_shapes_never_send(provider):
    _, sheet, request = provider
    for address in ("A:A", "A1:", "A0", "Tab!A1", "A1,B2", "B2:A1", "A1:A13", "A1')"):
        with pytest.raises(ValueError):
            sheet.read_range(address)
    for grid in (((1,),), ((1, 2), (3,)), ((None, None),) * 2):
        with pytest.raises(ValueError):
            sheet.write_range("A1:B2", grid)
    request.assert_not_called()


@pytest.mark.parametrize("failure", ["timeout", "server", "malformed"])
def test_ambiguous_write_is_never_replayed(provider, failure):
    _, sheet, request = provider
    if failure == "timeout":
        request.side_effect = requests.Timeout("private")
    elif failure == "server":
        request.return_value = Mock(status_code=503, ok=False, text="private")
    else:
        request.return_value.json.return_value = {}
    with pytest.raises(WorksheetWriteUnconfirmed) as exc:
        sheet.write_range("B2", (("private",),))
    assert "private" not in str(exc.value)
    request.assert_called_once()


def test_permission_error_is_redacted(provider):
    _, sheet, request = provider
    request.return_value = Mock(status_code=403, ok=False, text="private")
    with pytest.raises(RemoteApiError) as exc:
        sheet.write_range("B2", (("private",),))
    assert exc.value.status_code == 403
    assert exc.value.response_text is None
    assert not isinstance(exc.value, WorksheetWriteUnconfirmed)


def test_malformed_grid_is_not_silently_truncated(provider):
    _, sheet, request = provider
    request.return_value.json.return_value = {
        "spreadsheetId": "book",
        "valueRanges": [{"valueRange": {"values": [[1, 2]]}}],
        "rowIndex": 0,
        "columnIndex": 0,
        "rowCount": 1,
        "columnCount": 1,
        "values": [[]],
        "valueTypes": [["Empty"]],
    }
    with pytest.raises(RemoteApiError):
        sheet.read_range("A1")


def test_app_only_refused_at_excel_boundary(monkeypatch):
    app = Mock()
    app.acquire_token_for_client.return_value = {"access_token": "token"}
    monkeypatch.setattr("msal.ConfidentialClientApplication", Mock(return_value=app))
    auth = MicrosoftAuth.from_app_only("tenant", "client", "secret")
    with SharepointClient(auth=auth) as client:
        with pytest.raises(GraphAuthError, match="delegated"):
            client.excel.worksheet("drive", "item", "sheet")


def test_excel_formula_and_out_of_bounds_rejected():
    session = Mock()
    sheet = SharepointClient(access_token="test", session=session).excel.worksheet(
        "drive", "item", "sheet"
    )
    with pytest.raises(ValueError):
        sheet.write_range("A1", ((" =A2",),))
    with pytest.raises(ValueError):
        sheet.read_range("XFE1")
    session.request.assert_not_called()


def test_google_blank_range_and_raw_formula_text():
    session = Mock()
    request = session.request
    request.return_value = Mock(status_code=200, ok=True)
    request.return_value.json.side_effect = [
        {
            "spreadsheetId": "book",
            "valueRanges": [{"valueRange": {"range": "Tab!A1:B2"}}],
        },
        {"spreadsheetId": "book", "responses": [{"updatedRange": "Tab!B2"}]},
    ]
    sheet = GoogleDriveClient(
        credentials=Credentials(token="test"), session=session
    ).sheets.worksheet("book", 3)
    assert sheet.read_range("A1:B2") == ((None, None), (None, None))
    sheet.write_range("B2", (("=1+1",),))
    body = request.call_args.kwargs["json"]
    assert body["valueInputOption"] == "RAW"
    assert body["data"][0]["dataFilter"]["gridRange"]["sheetId"] == 3
    assert body["data"][0]["values"] == (("=1+1",),)


def test_implicit_clear_rejected(provider):
    _, sheet, request = provider
    with pytest.raises(ValueError):
        sheet.write_range("A1", (("",),))
    request.assert_not_called()


def test_sheets_rejects_mismatched_filter_on_write():
    session = Mock()
    session.request.return_value = Mock(status_code=200, ok=True)
    session.request.return_value.json.return_value = {
        "spreadsheetId": "book",
        "responses": [
            {"updatedRange": "Other!A1", "dataFilter": {"gridRange": {"sheetId": 7}}}
        ],
    }
    sheet = GoogleDriveClient(
        credentials=Credentials(token="test"), session=session
    ).sheets.worksheet("book", 3)
    with pytest.raises(WorksheetWriteUnconfirmed):
        sheet.write_range("A1", ((1,),))
    session.request.assert_called_once()


def test_literal_grid_checks_identity_and_clears_the_whole_owned_area():
    session = Mock()
    sheet = GoogleDriveClient(
        credentials=Credentials(token="test"), session=session
    ).sheets.worksheet("book", 0)
    response = session.request.return_value
    response.status_code = 200
    properties = {
        "sheetId": 0,
        "title": "Report",
        "sheetType": "GRID",
        "gridProperties": {"rowCount": 3, "columnCount": 2},
    }
    cell = {"userEnteredValue": {"stringValue": "001"}}
    tab = {"properties": properties, "data": [{"rowData": [{"values": [cell]}]}]}
    response.json.return_value = {"spreadsheetId": "book", "sheets": [tab]}
    assert sheet.read_literal_grid("A1:B3", title="Report") == (
        ("001", None),
        (None, None),
        (None, None),
    )
    for invalid in (
        dict(tab, merges=[{}]),
        dict(tab, properties=dict(properties, sheetId=1)),
        dict(tab, properties=dict(properties, hidden=True)),
        dict(
            tab,
            data=[
                {
                    "rowData": [
                        {"values": [{"userEnteredValue": {"formulaValue": '="001"'}}]}
                    ]
                }
            ],
        ),
    ):
        response.json.return_value["sheets"] = [invalid]
        with pytest.raises(RemoteApiError):
            sheet.read_literal_grid("A1:B3", title="Report")
    response.json.return_value = {"spreadsheetId": "book", "replies": [{}]}
    sheet.replace_grid("A1:B3", (("001", None),))
    call = session.request.call_args.kwargs
    assert call["url"].endswith("/book:batchUpdate")
    assert call["json"]["requests"] == [
        {
            "updateCells": {
                "fields": "userEnteredValue",
                "rows": [{"values": [cell, {}]}],
                "range": {
                    "sheetId": 0,
                    "startRowIndex": 0,
                    "endRowIndex": 3,
                    "startColumnIndex": 0,
                    "endColumnIndex": 2,
                },
            }
        }
    ]
    session.request.reset_mock()
    for invalid_rows in (
        (),
        (("x", "y"),) * 4,
        ((1, None),),
        (("x" * 2_000_000, None),),
    ):
        with pytest.raises(ValueError):
            sheet.replace_grid("A1:B3", invalid_rows)
    session.request.assert_not_called()


@pytest.mark.parametrize(
    "other", ["reader", "writer", "organizer", "commenter", "unknown"]
)
def test_only_authenticated_writer_and_readers_across_drive_pages(other):
    session = Mock()
    drive = GoogleDriveClient(credentials=Credentials(token="test"), session=session)
    email = "writer@example.org"

    def reply(data):
        response = Mock(status_code=200, ok=True)
        response.json.return_value = data
        return response

    session.request.side_effect = [
        reply({"user": {"emailAddress": email, "permissionId": "user"}}),
        reply({
            "permissions": [{"type": "user", "id": "user", "role": "writer"}],
            "nextPageToken": "more",
        }),
        reply({"permissions": [{"type": "group", "id": "other", "role": other}]}),
    ]
    if other == "reader":
        drive.require_exclusive_writer("book", email)
    else:
        with pytest.raises(RemoteApiError, match="exclusive"):
            drive.require_exclusive_writer("book", email)
    assert session.request.call_args.kwargs["params"]["pageToken"] == "more"
