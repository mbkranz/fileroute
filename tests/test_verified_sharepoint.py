"""A scripted Graph transport exercises public operations without credentials."""

from collections import deque

import pytest
import requests

from fileroute.clients.sharepoint import SharePointClient
from fileroute.exceptions import GraphApiDriveError, SharePointWriteUnconfirmed
from fileroute.models import ServiceType

FOLDER = {"id": "folder", "folder": {}, "parentReference": {"driveId": "drive"}}
FILE = {
    "id": "file",
    "name": "brief.docx",
    "eTag": "v1",
    "file": {},
    "webUrl": "https://example.sharepoint.com/document",
    "parentReference": {"driveId": "drive", "id": "folder"},
}
SIGNED = "https://storage.example/upload?signature=private"


class Session(requests.Session):
    def __init__(self, *responses):
        super().__init__()
        self.script = deque(responses)
        self.calls = []

    def request(self, method, url, *args, **kwargs):
        self.calls.append((method, url, kwargs))
        expected, status, data = self.script.popleft()
        assert method == expected
        if status is None:
            raise requests.ConnectionError(url)
        response = requests.Response()
        response.status_code = status
        if isinstance(data, bytes):
            response._content = data
        elif status == 302:
            response.headers["Location"] = data
        else:
            import json

            response._content = json.dumps(data).encode()
        return response


def ensure(session, payload=b"original", **kwargs):
    return SharePointClient(access_token="test", session=session).create_file_if_absent(
        "drive", "folder", "brief.docx", payload, **kwargs
    )


@pytest.mark.parametrize("status", [200, 201, None, 409])
def test_identity_only_create_never_downloads_or_replays(status):
    session = Session(
        ("GET", 200, FOLDER),
        ("GET", 404, {}),
        ("POST", 200, {"uploadUrl": SIGNED}),
        ("PUT", status, FILE),
        ("GET", 200, FILE),
    )
    item, created = ensure(session)
    assert item.id == "file" and created is (status in (200, 201))
    assert not session.script


def test_existing_item_is_observed_without_claiming_creation():
    session = Session(("GET", 200, FOLDER), ("GET", 200, FILE))
    item, created = ensure(session)
    assert item.id == "file" and not created
    assert not session.script


@pytest.mark.parametrize(
    "override",
    [
        {"id": "other"},
        {"name": "other.docx"},
        {"parentReference": {"driveId": "drive", "id": "other"}},
        {"parentReference": {"driveId": "other", "id": "folder"}},
        {"file": None},
        {"remoteItem": {}},
    ],
)
def test_identity_only_create_still_checks_the_upload_binding(override):
    session = Session(
        ("GET", 200, FOLDER),
        ("GET", 404, {}),
        ("POST", 200, {"uploadUrl": SIGNED}),
        ("PUT", 201, FILE),
        ("GET", 200, {**FILE, **override}),
    )
    with pytest.raises(GraphApiDriveError, match="file binding differs"):
        ensure(session)


def test_verified_reuses_only_same_identity_and_bytes():
    for content, last, ok in [
        (b"original", FILE, True),
        (b"altered", FILE, False),
        (b"original", {**FILE, "eTag": "changed"}, False),
        (b"original", {**FILE, "id": "new"}, False),
    ]:
        session = Session(
            ("GET", 200, FOLDER),
            ("GET", 200, FILE),
            ("GET", 200, content),
            ("GET", 200, last),
        )
        if ok:
            item, created = ensure(session, verify_content=True)
            assert item.id == "file" and not created
        else:
            with pytest.raises(GraphApiDriveError) as info:
                ensure(session, verify_content=True)
            assert info.value.status_code == 409
        assert not session.script


@pytest.mark.parametrize("status", [201, None, 409])
def test_create_or_reconcile_without_replay(status):
    session = Session(
        ("GET", 200, FOLDER),
        ("GET", 404, {}),
        ("POST", 200, {"uploadUrl": SIGNED}),
        ("PUT", status, FILE),
        ("GET", 200, FILE),
        ("GET", 302, SIGNED),
        ("GET", 200, b"original"),
        ("GET", 200, FILE),
    )
    item, created = ensure(session, verify_content=True)
    assert item.id == "file" and created is (status == 201)
    assert (
        session.calls[2][2]["json"]["item"]["@microsoft.graph.conflictBehavior"]
        == "fail"
    )
    assert session.calls[3][2]["headers"]["Content-Range"] == "bytes 0-7/8"
    for _, url, kwargs in session.calls:
        if url == SIGNED:
            assert not kwargs["headers"].get("Authorization")
            assert kwargs["allow_redirects"] is False
    assert not session.script


def test_unconfirmed_effect_is_safe_to_report():
    session = Session(
        ("GET", 200, FOLDER),
        ("GET", 404, {}),
        ("POST", 200, {"uploadUrl": SIGNED}),
        ("PUT", None, None),
        ("GET", 404, {}),
    )
    with pytest.raises(SharePointWriteUnconfirmed) as error:
        ensure(session)
    assert "signature" not in repr(error.value) and error.value.__context__ is None


def test_permission_denial_does_not_create():
    session = Session(("GET", 200, FOLDER), ("GET", 403, {"message": SIGNED}))
    with pytest.raises(GraphApiDriveError) as error:
        ensure(session)
    assert error.value.status_code == 403 and SIGNED not in str(error.value)


@pytest.mark.parametrize(
    "case", ["historical", "current", "wrong", "changed", "denied"]
)
def test_selected_version_content_stays_pinned(case):
    meta = {"id": "1.2", "lastModifiedDateTime": "2026-12-01T14:00:00Z"}
    latest = dict(meta, id="2" if case == "wrong" else "1.2")
    session = Session(
        ("GET", 200, meta),
        ("GET", {"historical": 200, "denied": 403}.get(case, 404), b"historical"),
        ("GET", 200, FILE),
        ("GET", 200, {"value": [latest]}),
        ("GET", 200, b"current"),
        ("GET", 200, dict(FILE, eTag="v2") if case == "changed" else FILE),
    )
    client = SharePointClient(session=session, access_token="test")
    if case in ("current", "historical"):
        assert client.download_version("drive", "file", "1.2") == (meta, case.encode())
    else:
        with pytest.raises(GraphApiDriveError) as exc:
            client.download_version("drive", "file", "1.2")
        assert (
            exc.value.status_code == {"wrong": 404, "changed": 412, "denied": 403}[case]
        )
    assert len(session.calls) == {"historical": 2, "denied": 2, "wrong": 4}.get(case, 6)


@pytest.mark.parametrize("value", ["unknown", "2026-12-01T14:00:00"])
def test_invalid_version_timestamp_cannot_authorize_a_content_read(value):
    session = Session(("GET", 200, {"id": "1", "lastModifiedDateTime": value}))
    client = SharePointClient(session=session, access_token="test")
    with pytest.raises(GraphApiDriveError, match="timestamp"):
        client.download_version("drive", "file", "1")
    assert len(session.calls) == 1


def test_verify_fragmented_create_with_a_preauthenticated_download():
    size = 10 * 320 * 1024
    data = b"a" * size + b"b"
    signed_download = "https://files.example/content?download=private"
    session = Session(
        ("GET", 200, FOLDER),
        ("GET", 404, {}),
        ("POST", 200, {"uploadUrl": SIGNED}),
        ("PUT", 202, {"nextExpectedRanges": [f"{size}-"]}),
        ("PUT", 201, {"id": "file"}),
        ("GET", 200, FILE),
        ("GET", 302, signed_download),
        ("GET", 200, data),
        ("GET", 200, FILE),
    )
    item, created = ensure(session, data, verify_content=True)
    assert item.id == "file" and created
    assert [
        call[2]["headers"]["Content-Range"]
        for call in session.calls
        if call[0] == "PUT"
    ] == [f"bytes 0-{size - 1}/{len(data)}", f"bytes {size}-{size}/{len(data)}"]
    _, _, download = session.calls[-2]
    assert not download["headers"].get("Authorization")
    assert download["allow_redirects"] is False


def test_list_lookup_and_conditional_update():
    from fileroute.clients.sharepoint import SharePointList

    url = "https://contoso.sharepoint.com/sites/site/Lists/Review%20queue"
    column = {"displayName": "Stage", "name": "Stage_0", "indexed": True}
    row = {"id": "7", "eTag": "a", "fields": {"Stage_0": "New"}}
    session = Session(
        ("GET", 200, {"id": "site"}),
        (
            "GET",
            200,
            {
                "value": [
                    {"id": "queue", "webUrl": url, "list": {"template": "genericList"}}
                ]
            },
        ),
        ("GET", 200, {"value": [column]}),
        (
            "GET",
            200,
            {"value": [], "@odata.nextLink": "https://graph.microsoft.com/next"},
        ),
        ("GET", 200, {"value": [row]}),
        ("GET", 200, row),
        ("PATCH", 200, {}),
        ("GET", 200, {"id": "library"}),
        ("GET", 200, FILE),
    )
    client = SharePointClient(
        session=session, access_token="test", host_url="contoso.sharepoint.com"
    )
    assert SharePointClient.parse_list_url(url) == "site"
    for invalid in (
        url + "?view=1",
        url.replace(".sharepoint.com", ".example.org"),
        url + "%2Fother",
    ):
        with pytest.raises(ValueError):
            SharePointClient.parse_list_url(invalid)
    source = client.resolve_list(url)
    assert source == SharePointList("site", "queue")
    assert client.list_columns(source, ["Stage"]) == {"Stage": column}
    assert client.list_item_ids(source, "Stage_0", "O'Neil") == ["7"]
    assert session.calls[3][2]["params"]["$filter"] == "fields/Stage_0 eq 'O''Neil'"
    assert client.get_list_item(source, "7", ["Stage_0"]) == row
    client.update_fields_if_match(source, "7", {"Stage_0": "Done"}, row["eTag"])
    _, address, options = session.calls[6]
    assert address.endswith("/lists/queue/items/7/fields")
    assert options["headers"]["If-Match"] == "a" and not options["allow_redirects"]
    library = SharePointList(source.site_id, client.library_list_id("drive"))
    assert client.lookup_drive_item(library, "3") == FILE
    assert session.calls[-1][1].endswith("/lists/library/items/3/driveItem")
    with pytest.raises(ValueError):
        client.resolve_list(url.replace("contoso", "other"))


def test_library_write_and_move_use_distinct_etags_and_never_replay():
    session = Session(
        ("GET", 200, {"fields": {}, "eTag": "list"}),
        ("PATCH", 412, {}),
        ("PATCH", None, None),
    )
    client = SharePointClient(session=session, access_token="test")
    row = client.get_list_item("drive", "file", ["Title"])
    with pytest.raises(GraphApiDriveError) as conflict:
        client.update_fields_if_match(
            "drive", "file", {"Title": "Example"}, row["eTag"]
        )
    assert conflict.value.status_code == 412
    with pytest.raises(ValueError):
        client.move_if_match("drive", "file", "archive", "*")
    with pytest.raises(GraphApiDriveError):
        client.move_if_match("drive", "file", "archive", "v1")
    _, patch, move = session.calls
    assert patch[1].endswith("/items/file/listItem/fields")
    assert patch[2]["headers"]["If-Match"] == "list"
    assert move[1].endswith("/items/file") and move[2]["headers"]["If-Match"] == "v1"
    assert move[2]["json"] == {"parentReference": {"id": "archive"}}


def test_current_version_and_exact_file_are_read_without_writing():
    meta = {"id": "2.0", "lastModifiedDateTime": "2026-12-01T14:00:00Z"}
    session = Session(
        ("GET", 200, FILE),
        ("GET", 200, FILE),
        ("GET", 200, {"value": [meta, {"id": "1.0"}]}),
        ("GET", 302, SIGNED),
        ("GET", 200, b"current"),
        ("GET", 200, FILE),
        ("GET", 200, FILE),
    )
    client = SharePointClient(session=session, access_token="test")
    assert client.file_in_folder("drive", "folder", "brief.docx").id == "file"
    assert client.get_file_metadata("drive", "file") == FILE
    assert client.download_current_version("drive", "file", expected=FILE) == (
        meta,
        b"current",
    )
    assert "Authorization" not in session.calls[4][2]["headers"]
    with pytest.raises(GraphApiDriveError, match="binding"):
        client.file_in_folder("drive", "other", "brief.docx")


def test_file_by_id_rejects_a_different_item_and_naive_version():
    session = Session(
        ("GET", 200, FILE),
        (
            "GET",
            200,
            {"value": [{"id": "1", "lastModifiedDateTime": "2026-01-01T12:00:00"}]},
        ),
    )
    client = SharePointClient(session=session, access_token="test")
    with pytest.raises(GraphApiDriveError, match="binding"):
        client.get_file_metadata("drive", "other")
    with pytest.raises(GraphApiDriveError, match="time zone"):
        client.latest_version("drive", "file")


def test_cli_list_and_library_schema_use_metadata_only(monkeypatch):
    import json

    from typer.testing import CliRunner

    from fileroute.cli import app

    site = "https://contoso.sharepoint.com/sites/demo"
    url = site + "/Lists/Intake"
    entry = {"id": "queue", "webUrl": url, "list": {"template": "genericList"}}
    lookup = {
        "displayName": "Source",
        "name": "Source_0",
        "lookup": {"listId": "tracker"},
    }
    title = {"displayName": "Title", "name": "Title", "text": {}}
    lookup_list = (("GET", 200, {"id": "site"}), ("GET", 200, {"value": [entry]}))
    session = Session(
        *lookup_list,
        *lookup_list,
        ("GET", 200, {"value": [title, lookup]}),
        ("GET", 200, {"id": "site"}),
        ("GET", 200, {"value": [{"id": "drive", "name": "Tracker"}]}),
        ("GET", 200, FOLDER),
        ("GET", 200, {"id": "tracker"}),
        ("GET", 200, {"value": [title]}),
        *lookup_list,
        ("GET", 200, {"value": [lookup]}),
    )

    def build(*, interactive=False):
        assert not interactive
        return SharePointClient(session=session, access_token="test")

    monkeypatch.setattr(SharePointClient, "open", build)
    runner = CliRunner()
    assert runner.invoke(app, ["auth", "check", "--url", url]).exit_code == 0
    args = ["sharepoint", "columns"]
    selected = runner.invoke(app, [*args, url, "Source"])
    assert selected.exit_code == 0, selected.output
    assert json.loads(selected.output) == {
        "siteId": "site",
        "listId": "queue",
        "columns": [lookup],
    }
    library = runner.invoke(app, [*args, site + "/Tracker/active"])
    assert library.exit_code == 0, library.output
    assert json.loads(library.output) == {
        "siteId": "site",
        "listId": "tracker",
        "columns": [title],
    }
    assert runner.invoke(app, [*args, site]).exit_code == 2
    assert runner.invoke(app, [*args, url, "source"]).exit_code == 1
    assert not session.script
    assert all(
        "/content" not in path and "/items" not in path for _, path, _ in session.calls
    )


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"eTag": "v2"},
        {"id": "other"},
        {"parentReference": {"driveId": "drive", "id": "moved"}},
    ],
)
def test_current_snapshot_is_bounded_and_stable(change):
    from fileroute.models import Location

    info = {
        **FILE,
        "@microsoft.graph.downloadUrl": SIGNED,
        "size": 4,
        "createdBy": {"user": {"id": "one", "url": SIGNED}},
    }
    session = Session(
        ("GET", 200, info), ("GET", 200, b"data"), ("GET", 200, {**FILE, **change})
    )
    client = SharePointClient(session=session, access_token="test")
    source = Location(
        serviceType=ServiceType.SHAREPOINT, driveId="drive", path="brief.docx"
    )
    if change:
        with pytest.raises(GraphApiDriveError):
            client.read_current(source)
    else:
        result = client.read_current(source)
        assert result.content == b"data" and result.metadata["createdBy"] == {
            "user": {"id": "one"}
        }
        assert result.metadata["size"] == 4 and SIGNED not in str(result.metadata)
    assert len(session.calls) == 3 and all(
        "/versions" not in url for _, url, _ in session.calls
    )


def test_delegated_list_create_never_replays_an_uncertain_post():
    from fileroute.clients.sharepoint import SharePointList

    session = Session(("GET", 200, {"id": "user"}), ("POST", None, None))
    client = SharePointClient(session=session, access_token="test")
    assert client.signed_in_user_id() == "user"
    source = SharePointList("site", "list")
    with pytest.raises(SharePointWriteUnconfirmed):
        client.create_list_item(source, {"Title": "private"})
    _, url, options = session.calls[-1]
    assert url == source.endpoint + "/items" and not options["allow_redirects"]
    assert options["json"] == {"fields": {"Title": "private"}}
