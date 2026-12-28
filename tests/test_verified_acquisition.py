from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from fileroute.acquisition import (
    VerifiedContent,
    acquire_verified,
    plan_incremental_pull,
)
from fileroute.clients.googledrive import (
    FOLDER_MIME,
    GDriveApiFile,
    checked_move,
    ensure_reserved_binary,
    observe_drive,
)
from fileroute.discovery import (
    DiscoveryObservation,
    _changed_observations,
    match_source_path,
)
from fileroute.exceptions import GoogleDriveError
from fileroute.models import Location, ServiceType


class Drive(Mock):
    def __init__(self):
        super().__init__(
            spec=["get_file", "create_file", "export_file", "files", "writes", "race"]
        )
        self.files = {
            key: GDriveApiFile(
                id=key,
                name=name,
                parents=parents,
                mimeType=mime,
                trashed=False,
                version="1",
            )
            for key, name, parents, mime in [
                ("root", "Root", [], FOLDER_MIME),
                ("folder", "Ready", ["root"], FOLDER_MIME),
                ("doc", "Proposal", ["folder"], "application/vnd.google-apps.document"),
            ]
        }
        self.race = False
        self.writes = 0

    def get_file(self, key, **kwargs):
        if key not in self.files:
            raise GoogleDriveError("Unavailable", status_code=404)
        return self.files[key].model_copy(deep=True)

    def export_file(self, key, *, mime_type, output_path):
        Path(output_path).write_bytes(b"export")
        if self.race:
            self.files["folder"].name = "Review"

    def create_file(self, name, parent, source, mime_type, metadata):
        self.writes += 1
        self.files[metadata["id"]] = GDriveApiFile(
            id=metadata["id"],
            name=name,
            parents=[parent],
            mimeType=mime_type,
            version="1",
            trashed=False,
            appProperties=metadata["appProperties"],
        )
        raise GoogleDriveError("Lost response")


def test_export_survives_extensionless_name_and_rejects_ancestor_change(tmp_path):
    drive = Drive()
    source = observe_drive(drive, "doc", root_id="root")
    assert source.relative_path == "Ready/Proposal"
    template = Location(
        path="root", resourcePathTemplate="{stage}/{filename}", matchPathSegments=True
    )
    assert match_source_path(template, source.relative_path) == {
        "stage": "Ready",
        "filename": "Proposal",
    }
    assert match_source_path(template, "Ready/archive/Proposal") is None
    path = tmp_path / "capture.docx"
    receipt = acquire_verified(drive, source, path, export_mime="application/example")
    assert receipt.raw.read_bytes() == b"export"
    drive.race = True
    path.write_bytes(b"previous")
    with pytest.raises(ValueError, match="changed"):
        acquire_verified(drive, source, path, export_mime="application/example")
    assert path.read_bytes() == b"previous"
    assert _changed_observations(
        {"relativePath": "Ready/Proposal", "parents": ["folder"]},
        {"relativePath": "Review/Proposal", "parents": ["folder"]},
    ) == ["moved"]


def test_reuse_requires_matching_verified_content_and_export():
    row = DiscoveryObservation(
        resource="file",
        scope="review",
        service_type=ServiceType.GOOGLE_DRIVE,
        service_id="doc",
        statuses=["moved"],
        metadata={"version": "1", "mimeType": "native"},
    )
    prior = VerifiedContent(
        service_type=ServiceType.GOOGLE_DRIVE,
        service_id="doc",
        version="1",
        mime_type="native",
        export_mime="docx",
        sha256="a" * 64,
    )
    assert plan_incremental_pull([row])[0].action == "acquire"
    assert (
        plan_incremental_pull([row], verified=(prior,), export_mime="docx")[0].action
        == "reuse"
    )
    assert (
        plan_incremental_pull([row], verified=(prior,), export_mime="pdf")[0].action
        == "acquire"
    )
    row.metadata.pop("version")
    assert (
        plan_incremental_pull([row], verified=(prior,), export_mime="docx")[0].action
        == "acquire"
    )


def test_reserved_upload_lost_response_and_unsupported_and_stale_move(tmp_path):
    drive = Drive()

    def reserve():
        return ensure_reserved_binary(
            drive,
            "reserved",
            parent="folder",
            name="copy.docx",
            source=tmp_path,
            mime_type="application/binary",
            properties={"pr": "1"},
        )

    source = reserve()
    assert reserve() == source and drive.writes == 1
    assert checked_move(drive, source, "done").outcome == "unsupported"
    drive.get_file_with_etag = lambda key: (drive.get_file(key), "etag")

    def stale(*args):
        raise GoogleDriveError("changed", status_code=412)

    drive.move_if_match = stale
    assert (
        checked_move(drive, source, "done", conditional_supported=True).outcome
        == "stale"
    )


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "moved",
        "bad-bytes",
        "changed",
        "wrong-source",
        "renamed",
        "wrong-checksum",
    ],
)
def test_reservation_can_verify_one_retained_revision(case):
    from fileroute.clients.googledrive import DriveEffectUnconfirmed

    drive = Drive()
    digest = sha256(b"approved").hexdigest()
    file = drive.files["doc"]
    file.mimeType = "application/binary"
    file.headRevisionId = "r1"
    file.sha256Checksum = "0" * 64 if case == "wrong-checksum" else digest
    if case == "moved":
        file.parents = ["elsewhere"]

    def read(*args, **kwargs):
        file.version = "2"
        if case == "changed":
            file.headRevisionId = "r2"
        return b"bad" if case == "bad-bytes" else b"approved"

    drive.read_binary_revision = Mock(side_effect=read)

    def reserve():
        assert file.mimeType
        return ensure_reserved_binary(
            drive,
            "doc",
            parent="folder",
            name="Other" if case == "renamed" else "Proposal",
            properties={},
            mime_type=file.mimeType,
            source=b"wrong" if case == "wrong-source" else b"approved",
            retain_revision_sha256=digest,
        )

    if case == "ok":
        assert reserve().revision_id == "r1"
    else:
        invalid = case in ("moved", "wrong-source", "renamed", "wrong-checksum")
        with pytest.raises(ValueError if invalid else DriveEffectUnconfirmed):
            reserve()
        if invalid:
            drive.read_binary_revision.assert_not_called()
            return
    drive.read_binary_revision.assert_called_once_with("doc", "r1", retain=True)


def test_segment_inventory_skips_other_roots_and_compares_the_live_path(
    tmp_path, monkeypatch
):
    from fileroute.acquisition import discovered_drive_file
    from fileroute.clients.googledrive import GDriveItem
    from fileroute.discovery import discover_report

    drive = Drive()
    drive.files["process"] = GDriveApiFile(
        id="process",
        name="process",
        parents=["root"],
        mimeType=FOLDER_MIME,
        trashed=False,
    )
    drive.files["cache"] = GDriveApiFile(
        id="cache", name="cache", parents=["root"], mimeType=FOLDER_MIME, trashed=False
    )
    drive.files["folder"].parents = ["process"]
    visited = []

    def children(key, **kwargs):
        visited.append(key)
        return [file for file in drive.files.values() if file.parents == [key]]

    drive.list_children = children
    monkeypatch.setattr(
        drive,
        "get_item",
        lambda location: GDriveItem._from_api_response(
            drive.get_file(location.service_id), drive
        ),
        raising=False,
    )
    descriptor = tmp_path / "catalog.yaml"
    descriptor.write_text(
        "path: stage\ntargets: {}\nsources:\n  source:\n    uri: https://drive.google.com/drive/folders/root\n    resourcePathTemplate: 'process/{stage}/{filename}'\n    matchPathSegments: true\n"
    )
    report = discover_report(descriptor, root=tmp_path, client=drive)
    assert report.complete and "cache" not in visited
    (row,) = report.observations
    assert row.path_properties["stage"] == "Ready"
    assert discovered_drive_file(row) == observe_drive(drive, "doc", root_id="root")
    drive.files["other"] = drive.files["folder"].model_copy(update={"id": "other"})
    ambiguous = discover_report(
        descriptor, root=tmp_path, previous=report.inventory, client=drive
    )
    assert not ambiguous.complete and "Ambiguous" in ambiguous.errors[0]


def test_missing_or_modified_raw_product_requires_a_pull(tmp_path):
    row = DiscoveryObservation(
        resource="doc",
        scope="review",
        service_type=ServiceType.GOOGLE_DRIVE,
        service_id="doc",
        statuses=["unchanged"],
        metadata={"version": "1", "mimeType": "binary"},
    )
    raw = tmp_path / "raw"
    prior = VerifiedContent(
        service_type=ServiceType.GOOGLE_DRIVE,
        service_id="doc",
        version="1",
        mime_type="binary",
        sha256="a" * 64,
        raw=raw,
    )
    assert plan_incremental_pull([row], verified=(prior,))[0].action == "acquire"
    raw.write_bytes(b"unexpected")
    assert plan_incremental_pull([row], verified=(prior,))[0].action == "acquire"


def test_listing_refresh_preserves_current_provider_facts():
    from fileroute.clients.googledrive import GDriveItem

    drive = Drive()
    drive.files["doc"].appProperties = {"brief": "one"}
    item = GDriveItem._from_api_response(drive.files["doc"], drive)
    drive.files["doc"].appProperties = {"brief": "two"}
    drive.files["doc"].sha256Checksum = "a" * 64
    assert item.observed_metadata["appProperties"] == {"brief": "one"}
    item.refresh()
    assert item.observed_metadata["appProperties"] == {"brief": "two"}
    assert item.observed_metadata["sha256Checksum"] == "a" * 64
    drive.files["doc"].appProperties = {}
    drive.files["doc"].sha256Checksum = None
    item.refresh()
    assert "sha256Checksum" not in item.observed_metadata
    assert "appProperties" not in item.observed_metadata


def test_incremental_reuse_is_qualified_by_sharepoint_library():
    observation = DiscoveryObservation(
        resource="file",
        scope="",
        statuses=["unchanged"],
        service_type=ServiceType.SHAREPOINT,
        drive_id="A",
        service_id="item",
        metadata={"version": "1", "mimeType": "binary"},
    )
    receipt = VerifiedContent(
        service_type=ServiceType.SHAREPOINT,
        service_id="item",
        version="1",
        mime_type="binary",
        sha256="a" * 64,
    )
    same = receipt.model_copy(update={"drive_id": "A"})
    other = receipt.model_copy(update={"drive_id": "B", "version": "2"})

    for old in (receipt, other):
        assert (
            plan_incremental_pull([observation], verified=(old,))[0].action == "acquire"
        )
    assert (
        plan_incremental_pull([observation], verified=(same, other))[0].action
        == "reuse"
    )
    unqualified = observation.model_copy(update={"drive_id": None})
    assert (
        plan_incremental_pull([unqualified], verified=(receipt,))[0].action == "acquire"
    )
    with pytest.raises(ValueError, match="Duplicate"):
        plan_incremental_pull([observation], verified=(same, same))


def test_checked_move_compares_the_etagged_observation_and_reads_back_the_effect():
    drive = Drive()
    source = observe_drive(drive, "doc", root_id="root")
    current = drive.get_file("doc")
    current.name = "Different"
    drive.get_file_with_etag = lambda key: (current, "etag")
    assert (
        checked_move(drive, source, "root", conditional_supported=True).outcome
        == "stale"
    )
    outside = observe_drive(drive, "doc", root_id="other")
    assert outside.relative_path is None
    assert (
        checked_move(drive, outside, "root", conditional_supported=True).outcome
        == "stale"
    )
    current.name = source.name
    current.webViewLink = "https://drive.google.com/open?id=doc"

    def move(key, parent, destination, etag):
        assert (key, parent, destination, etag) == ("doc", "folder", "root", "etag")
        drive.files[key].parents = [destination]
        raise GoogleDriveError("Lost response")

    drive.move_if_match = move
    moved = checked_move(drive, source, "root", conditional_supported=True)
    assert moved.outcome == "completed"
    assert moved.observation == observe_drive(drive, "doc", root_id="root")
    drive.files["doc"].parents = ["folder"]
    drive.move_if_match = lambda *args: None
    failed = checked_move(drive, source, "root", conditional_supported=True)
    assert failed.outcome == "unconfirmed" and failed.observation is None


def test_verified_acquisition_rejects_symlinked_destination(tmp_path):
    drive = Drive()
    source = observe_drive(drive, "doc")
    actual = tmp_path / "actual"
    actual.mkdir()
    (actual / "capture").write_bytes(b"original")
    link = tmp_path / "alias"
    link.symlink_to(actual, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        acquire_verified(
            drive, source, link / "capture", export_mime="application/example"
        )
    assert (actual / "capture").read_bytes() == b"original"


@pytest.mark.parametrize(
    "case", ["lost", "stale", "moved", "missing", "different", "same", "conflict"]
)
def test_drive_conditional_replacement(case, monkeypatch):
    from fileroute.clients.googledrive import DriveEffectUnconfirmed, GoogleDriveClient

    drive = Drive()
    item = drive.files["doc"]
    item.mimeType = "text/csv"
    digest = sha256(b"new").hexdigest()
    item.sha256Checksum = digest if case == "same" else "old"
    before = observe_drive(drive, "doc")
    if case == "stale":
        item.version = "2"
    client = GoogleDriveClient(credentials=Mock(valid=True, token="fixture"))
    monkeypatch.setattr(client, "get_file", drive.get_file)
    monkeypatch.setattr(
        client,
        "get_file_with_etag",
        lambda key: (drive.get_file(key), None if case == "missing" else '"tag"'),
    )
    client.download_file = Mock(return_value=b"bad" if case == "different" else b"new")

    def patch(method, url, **kwargs):
        assert method == "PATCH" and url.endswith("/doc")
        assert kwargs["headers"]["If-Match"] == '"tag"' and kwargs["data"] == b"new"
        if case == "conflict":
            raise GoogleDriveError("stale", status_code=412)
        item.version = "2"
        item.sha256Checksum = digest
        if case == "moved":
            item.parents = ["other"]
        if case == "lost":
            raise GoogleDriveError("lost")

    client._request = Mock(side_effect=patch)
    if case in ("same", "lost"):
        actual = client.replace_binary_if_match(before, b"new")
        assert actual == observe_drive(drive, "doc")
        client.download_file.assert_called_once_with("doc")
    else:
        error = {
            "missing": ValueError,
            "stale": GoogleDriveError,
            "conflict": GoogleDriveError,
        }.get(case, DriveEffectUnconfirmed)
        with pytest.raises(error):
            client.replace_binary_if_match(before, b"new")
    assert client._request.call_count == int(case not in ("stale", "missing", "same"))


@pytest.mark.parametrize("case", ["lost", "stale", "moved", "changed", "conflict"])
def test_conditional_rename(case):
    from fileroute.clients.googledrive import DriveEffectUnconfirmed, GoogleDriveClient

    drive = Drive()
    item = drive.files["doc"]
    item.mimeType = "application/octet-stream"
    item.sha256Checksum = "digest"
    before = observe_drive(drive, "doc", root_id="root")
    client = GoogleDriveClient(credentials=Mock(valid=True, token="fixture"))
    client.get_file = Mock(side_effect=drive.get_file)
    client.get_file_with_etag = Mock(return_value=(item, '"tag"'))
    if case == "stale":
        item.version = "2"

    def patch(method, url, **kwargs):
        assert method == "PATCH" and url.endswith("/doc")
        assert kwargs["headers"] == {"If-Match": '"tag"'}
        assert kwargs["json"] == {"name": "review.docx"}
        if case == "conflict":
            raise GoogleDriveError("changed", status_code=412)
        item.name = "review.docx"
        if case == "moved":
            item.parents = ["root"]
        if case == "changed":
            item.sha256Checksum = "other"
        raise GoogleDriveError("lost")

    client._request = Mock(side_effect=patch)
    if case == "lost":
        assert client.rename_binary_if_match(before, "review.docx").name == item.name
    else:
        with pytest.raises(
            GoogleDriveError
            if case in ("conflict", "stale")
            else DriveEffectUnconfirmed
        ):
            client.rename_binary_if_match(before, "review.docx")
    assert client._request.call_count == int(case != "stale")
