"""A scripted Graph transport exercises public operations without credentials."""

from collections import deque

import pytest
import requests

from fileroute.clients.sharepoint import SharepointClient
from fileroute.exceptions import GraphApiDriveError, SharepointWriteUnconfirmed

FOLDER = {"id": "folder", "folder": {}, "parentReference": {"driveId": "drive"}}
FILE = {
    "id": "file",
    "name": "term.docx",
    "eTag": "v1",
    "file": {},
    "webUrl": "https://example.sharepoint.com/document",
    "parentReference": {"driveId": "drive", "id": "folder"},
}
SIGNED = "https://storage.example/upload?signature=private"


class Session:
    def __init__(self, *responses):
        self.script = deque(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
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
    return SharepointClient(access_token="test", session=session).create_file_if_absent(
        "drive", "folder", "term.docx", payload, **kwargs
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
    with pytest.raises(SharepointWriteUnconfirmed) as error:
        ensure(session)
    assert "signature" not in repr(error.value) and error.value.__context__ is None


def test_permission_denial_does_not_create():
    session = Session(("GET", 200, FOLDER), ("GET", 403, {"message": SIGNED}))
    with pytest.raises(GraphApiDriveError) as error:
        ensure(session)
    assert error.value.status_code == 403 and SIGNED not in str(error.value)


@pytest.mark.parametrize("status", [200, 404])
def test_selected_version_content_stays_pinned(status):
    meta = {"id": "1.2", "lastModifiedDateTime": "2026-12-01T14:00:00Z"}
    session = Session(("GET", 200, meta), ("GET", status, b"historical"))
    client = SharepointClient(session=session, access_token="test")
    if status == 200:
        assert client.download_version("drive", "file", "1.2") == (meta, b"historical")
    else:
        with pytest.raises(GraphApiDriveError):
            client.download_version("drive", "file", "1.2")
    assert session.calls[1][1].endswith("/versions/1.2/content")


@pytest.mark.parametrize("value", ["unknown", "2026-12-01T14:00:00"])
def test_invalid_version_timestamp_cannot_authorize_a_content_read(value):
    session = Session(("GET", 200, {"id": "1", "lastModifiedDateTime": value}))
    client = SharepointClient(session=session, access_token="test")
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
