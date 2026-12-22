from unittest.mock import Mock, call

import pytest

from fileroute.clients.googledrive import (
    GoogleDriveClient,
    observe_drive,
    GDriveApiFile,
)
from fileroute.exceptions import GoogleDriveError


def metadata(retained=False, **kwargs):
    response = Mock()
    response.json.return_value = {
        "id": "rev_1",
        "mimeType": "application/octet-stream",
        "keepForever": retained,
        **kwargs,
    }
    return response


def test_revision_is_independent_of_metadata_version():
    client = Mock()
    client.get_file.return_value = GDriveApiFile(
        id="file",
        headRevisionId="rev_1",
        version="5",
        trashed=False,
        mimeType="application/octet-stream",
    )
    assert observe_drive(client, "file").revision_id == "rev_1"
    client.get_file.return_value.headRevisionId = "rev_2"
    second = observe_drive(client, "file")
    assert second.revision_id == "rev_2" and second.version == "5"


@pytest.mark.parametrize("status", [None, 408, 429, 503, 200])
def test_retain_and_recheck_before_reading_exact_bytes(status):
    result = (
        Mock()
        if status == 200
        else GoogleDriveError("lost response", status_code=status)
    )
    client = Mock()
    client._request.side_effect = [
        metadata(),
        result,
        metadata(True),
        Mock(content=b"sent"),
    ]
    assert (
        GoogleDriveClient.read_binary_revision(client, "file", "rev_1", retain=True)
        == b"sent"
    )
    calls = client._request.call_args_list
    assert [c.args[0] for c in calls] == ["GET", "PATCH", "GET", "GET"]
    assert all(c.args[1].endswith("/files/file/revisions/rev_1") for c in calls)
    assert calls[1].kwargs["json"] == {"keepForever": True}
    assert calls[-1] == call("GET", calls[0].args[1], params={"alt": "media"})


@pytest.mark.parametrize(
    "observation",
    [
        metadata(),
        metadata(True, id="other"),
        metadata(True, mimeType="application/vnd.google-apps.document"),
    ],
)
def test_read_fails_closed_without_writes(observation):
    client = Mock()
    client._request.return_value = observation
    with pytest.raises(GoogleDriveError):
        GoogleDriveClient.read_binary_revision(client, "file", "rev_1")
    client._request.assert_called_once()


def test_rejected_retention_is_not_treated_as_a_lost_response():
    client = Mock()
    client._request.side_effect = [
        metadata(),
        GoogleDriveError("denied", status_code=403),
    ]
    with pytest.raises(GoogleDriveError, match="denied"):
        GoogleDriveClient.read_binary_revision(client, "file", "rev_1", retain=True)
    assert client._request.call_count == 2


def test_invalid_revision_cannot_change_the_request_path():
    client = Mock()
    with pytest.raises(ValueError):
        GoogleDriveClient.read_binary_revision(client, "file", "../current")
    client._request.assert_not_called()


def test_unconfirmed_write_cannot_authorize_download():
    client = Mock()
    client._request.return_value = metadata()
    with pytest.raises(GoogleDriveError, match="confirm"):
        GoogleDriveClient.read_binary_revision(client, "file", "rev_1", retain=True)
    assert client._request.call_count == 3
