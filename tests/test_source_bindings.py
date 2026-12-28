"""A source locator selects an ID, scoped path, or URI lookup."""

import json
from pathlib import Path

import pytest
from expectations import required
from jsonschema import Draft202012Validator
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.clients.googledrive import (
    FOLDER_MIME,
    GDriveApiDrive,
    GDriveApiFile,
    GoogleDriveClient,
)
from fileroute.descriptor import load, resolve
from fileroute.diagram import load_graph
from fileroute.discovery import (
    DiscoveryScan,
    ReconcileDiscoveryRequest,
    reconcile_discovery,
)
from fileroute.exceptions import AmbiguousPathError, GoogleDriveError
from fileroute.models import Catalog, Location, Resource, ServiceType
from fileroute.transfer import plan_pull, pull


def source(**fields):
    return {
        "serviceType": "GoogleDrive",
        "drive": "Reviews",
        "path": "Review/current.txt",
        **fields,
    }


def catalog(location, *, name="report"):
    return {
        "resources": {
            name: {"path": "local/current.txt", "sources": {"source": location}}
        }
    }


@pytest.fixture
def drive(monkeypatch):
    client = GoogleDriveClient.__new__(GoogleDriveClient)
    files = {
        "review": GDriveApiFile(
            id="review",
            name="Review",
            driveId="reviews-drive",
            parents=["reviews-drive"],
            mimeType=FOLDER_MIME,
            trashed=False,
        ),
        "file-a": GDriveApiFile(
            id="file-a",
            name="current.txt",
            driveId="reviews-drive",
            parents=["ready"],
            mimeType="text/plain",
            trashed=False,
        ),
        "file-b": GDriveApiFile(
            id="file-b",
            name="current.txt",
            driveId="reviews-drive",
            parents=["review"],
            mimeType="text/plain",
            trashed=False,
        ),
    }

    def get_file(file_id):
        if file_id not in files:
            raise FileNotFoundError(file_id)
        return files[file_id]

    def resolve_descendant(*, parent_id, name, drive_id):
        return [
            item
            for item in files.values()
            if item.parents == [parent_id]
            and item.name == name
            and item.driveId == drive_id
        ]

    monkeypatch.setattr(client, "get_file", get_file)
    monkeypatch.setattr(client, "resolve_descendant", resolve_descendant)
    monkeypatch.setattr(
        client,
        "list_drives",
        lambda: [GDriveApiDrive(id="reviews-drive", name="Reviews")],
    )
    monkeypatch.setattr(client, "download_file", lambda file_id: file_id.encode())
    monkeypatch.setattr(client, "close", lambda: None)
    monkeypatch.setattr(GoogleDriveClient, "open", lambda profile=None, **kw: client)
    return client, files


@pytest.mark.parametrize(
    "locator_fields, expected_id",
    [
        ({"path": None, "drive": None}, "file-a"),
        ({"locateBy": "serviceId"}, "file-a"),
        ({"locateBy": "path"}, "file-b"),
    ],
)
def test_pull_can_follow_the_saved_id_or_the_current_path(
    tmp_path, drive, locator_fields, expected_id
):
    path = tmp_path / "catalog.json"
    location = source(serviceId="file-a", **locator_fields)
    path.write_text(json.dumps(catalog(location)))

    before = path.read_bytes()
    (receipt,) = pull(plan_pull(path, root=tmp_path, selector="report"))

    assert receipt.source_id == expected_id
    assert receipt.source_path == (
        "Review/current.txt" if expected_id == "file-b" else None
    )
    assert path.read_bytes() == before
    assert (tmp_path / "local/current.txt").read_text() == expected_id


def test_path_bound_pull_emits_refreshed_metadata_in_both_json_receipts(
    tmp_path, drive, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    descriptor = tmp_path / "catalog.json"
    locator = source(
        serviceId="file-a",
        uri="https://drive.google.com/file/d/file-a/view",
        locateBy="path",
    )
    descriptor.write_text(json.dumps(catalog(locator)))
    before = descriptor.read_bytes()

    result = CliRunner().invoke(
        app, ["pull", str(descriptor), "--format", "json", "--run-dir", "runs"]
    )

    assert result.exit_code == 0, result.output
    (receipt,) = json.loads(result.stdout)
    assert receipt["source_id"] == "file-b"
    assert receipt["source_path"] == "Review/current.txt"
    assert receipt["source_scope"] == {
        "root_id": "reviews-drive",
        "drive_id": "reviews-drive",
    }
    assert receipt["source_url"] == "https://drive.google.com/file/d/file-b/view"
    assert json.loads(Path(receipt["report"]).read_text()) == receipt
    assert descriptor.read_bytes() == before


@pytest.mark.parametrize(
    "fields,expected_id",
    [({"locateBy": "path"}, "file-b"), ({"path": None, "drive": None}, "file-a")],
)
def test_pull_write_preserves_path_and_id_bindings(
    tmp_path, drive, fields, expected_id
):
    descriptor = tmp_path / "catalog.json"
    descriptor.write_text(json.dumps(catalog(source(serviceId="file-a", **fields))))
    (receipt,) = pull(plan_pull(descriptor, root=tmp_path), write=True)
    assert receipt.metadata_written, receipt.metadata_error
    restored = required(load(descriptor).resources["report"].sources)["source"]
    assert restored.service_id == expected_id
    assert restored.source_locator() == (
        ("path", "Review/current.txt")
        if fields.get("locateBy") == "path"
        else ("serviceId", "file-a")
    )
    assert restored.last_pull_date_time is not None


@pytest.mark.parametrize(
    "fields,expected_id",
    [
        ({"uri": "https://drive.google.com/file/d/file-a/view"}, "file-a"),
        (
            {
                "uri": "https://drive.google.com/file/d/file-b/view",
                "serviceId": "file-a",
                "serviceType": "GoogleDrive",
                "locateBy": "serviceId",
            },
            "file-a",
        ),
        (
            {
                "uri": "https://drive.google.com/file/d/file-b/view",
                "serviceId": "file-a",
                "locateBy": "uri",
            },
            "file-b",
        ),
    ],
)
def test_direct_lookup_uses_only_the_chosen_locator(drive, fields, expected_id):
    client, _ = drive
    location = Location.model_validate(fields)
    assert client.get_item(location).id == expected_id


def test_uri_locator_does_not_resolve_a_drive_search(drive):
    client, _ = drive
    location = Location(uri="https://drive.google.com/drive/search?id=file-a")
    with pytest.raises(ValueError, match="file or folder URI"):
        client.get_item(location)


def test_direct_path_lookup_normalizes_and_prefers_drive_id_scope(drive):
    client, _ = drive
    by_path = Location.model_validate(
        source(
            path="Review//current.txt",
            drive="Ignored name",
            driveId="reviews-drive",
            serviceId="file-a",
            locateBy="path",
        )
    )

    assert client.get_item(by_path).id == "file-b"


@pytest.mark.parametrize(
    "failure", ["missing_id", "missing_path", "ambiguous_path", "ambiguous_parent"]
)
def test_selected_lookup_failure_never_falls_back(drive, failure):
    client, files = drive
    selector = "serviceId" if failure == "missing_id" else "path"
    location = Location.model_validate(source(serviceId="file-a", locateBy=selector))
    if failure == "missing_id":
        del files["file-a"]
    elif failure == "missing_path":
        del files["file-b"]
    elif failure == "ambiguous_parent":
        files["extra"] = files["review"].model_copy(update={"id": "extra"})
    else:
        files["extra"] = files["file-b"].model_copy(update={"id": "extra"})

    error = AmbiguousPathError if failure.startswith("ambiguous") else FileNotFoundError
    with pytest.raises(error):
        client.get_item(location)


def test_drive_id_reports_moved_path_only_when_lineage_is_accessible(
    tmp_path, drive, monkeypatch
):
    client, files = drive
    files["file-a"].name = "renamed.txt"
    files["ready"] = GDriveApiFile(
        id="ready",
        name="Ready",
        parents=["reviews-drive"],
        mimeType=FOLDER_MIME,
        trashed=False,
    )
    files["reviews-drive"] = GDriveApiFile(
        id="reviews-drive", name="Reviews", mimeType=FOLDER_MIME, trashed=False
    )
    locator = source(
        serviceId="file-a",
        rootId="reviews-drive",
        uri="https://drive.google.com/file/d/old",
        locateBy="serviceId",
    )
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog(locator)))
    before = path.read_bytes()

    (receipt,) = pull(plan_pull(path, root=tmp_path))
    assert receipt.source_path == "Ready/renamed.txt"
    assert receipt.source_scope["root_id"] == "reviews-drive"
    assert receipt.source_id == "file-a"
    assert path.read_bytes() == before

    get_file = client.get_file
    status = 403
    reason = "insufficientFilePermissions"

    def lookup(item_id):
        if item_id == "ready":
            raise GoogleDriveError(
                "ancestor could not be inspected",
                status_code=status,
                response_json={"error": {"errors": [{"reason": reason}]}},
            )
        return get_file(item_id)

    monkeypatch.setattr(client, "get_file", lookup)
    (receipt,) = pull(plan_pull(path, root=tmp_path))
    assert receipt.source_id == "file-a" and receipt.source_path is None
    assert path.read_bytes() == before
    refreshed = required(resolve(load(path), online=True).resources["report"].sources)[
        "source"
    ]
    assert refreshed.path is None and refreshed.service_id == "file-a"
    write = CliRunner().invoke(app, ["resolve", str(path), "--online", "--write"])
    assert write.exit_code == 0, write.output
    assert (
        "path"
        not in json.loads(path.read_text())["resources"]["report"]["sources"]["source"]
    )

    reason = "rateLimitExceeded"
    with pytest.raises(GoogleDriveError, match="could not be inspected"):
        pull(plan_pull(path, root=tmp_path))


@pytest.mark.parametrize("drive_name", ["Reviews", None])
def test_pull_dry_run_validates_path_locator_without_authenticating(
    tmp_path, monkeypatch, drive_name
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        GoogleDriveClient,
        "open",
        lambda profile=None, **kw: pytest.fail("authenticated"),
    )
    path = tmp_path / "catalog.json"
    path.write_text(
        json.dumps(
            catalog(source(drive=drive_name, serviceId="file-a", locateBy="path"))
        )
    )

    result = CliRunner().invoke(app, ["pull", str(path), "--dry-run"])

    if drive_name is None:
        assert result.exit_code == 1, result.output
        assert "drive" in result.output.lower()
    else:
        assert result.exit_code == 0, result.output
        assert "Would download" in result.output
    assert not (tmp_path / "local/current.txt").exists()


@pytest.mark.parametrize("saved_id", [{}, {"serviceId": "file-a"}])
def test_resolve_selected_path_refreshes_id_only_in_linked_owner(
    tmp_path, drive, saved_id
):
    parent = tmp_path / "catalog.json"
    owner = tmp_path / "review.json"
    parent.write_text(json.dumps({"catalogs": {"review": {"descriptor": owner.name}}}))
    before = parent.read_bytes()
    location = source(path="Review//current.txt", locateBy="path", **saved_id)
    owner.write_text(json.dumps(catalog(location, name="targets")))

    result = CliRunner().invoke(
        app,
        [
            "resolve",
            str(parent),
            "--select",
            "/catalogs/review/resources/targets/sources/source",
            "--online",
            "--write",
        ],
    )

    assert result.exit_code == 0, result.output
    stored = required(load(owner).resources["targets"].sources)["source"]
    metadata = stored.model_dump(mode="json", by_alias=True, exclude_unset=True)
    assert metadata == {
        **location,
        "serviceId": "file-b",
        "uri": "https://drive.google.com/file/d/file-b/view",
        "entityType": "File",
    }
    assert parent.read_bytes() == before


def test_discovery_matches_scoped_path_not_previous_id(tmp_path):
    authored = source(rootId="folder", serviceId="file-a", locateBy="path")
    document = Catalog.model_validate(catalog(authored))
    observed = Resource(
        path="local/ready.txt",
        sources={
            "source": Location.model_validate({
                "uri": "https://drive.google.com/file/d/file-b/view",
                "serviceId": "file-b",
                "serviceType": ServiceType.GOOGLE_DRIVE,
                "rootId": "folder",
                "path": "Review/current.txt",
                "locateBy": "serviceId",
                "discovery": {"relativePath": "Review/current.txt", "version": "2"},
            })
        },
    )

    report = reconcile_discovery(
        ReconcileDiscoveryRequest(
            catalog=document,
            scans=[DiscoveryScan(scope="", resources={"new_name": observed})],
            descriptor=tmp_path / "catalog.json",
            root=tmp_path,
        )
    )

    assert report.complete
    assert list(report.catalog.resources) == ["report"]
    assert report.catalog.resources is not None
    bound = required(report.catalog.resources["report"].sources)["source"]
    assert bound.model_dump(mode="json", by_alias=True, exclude_unset=True) == {
        **authored,
        "serviceId": "file-b",
        "uri": "https://drive.google.com/file/d/file-b/view",
        "discovery": {"relativePath": "Review/current.txt", "version": "2"},
    }


@pytest.mark.parametrize("selector", ["path", "serviceId", "uri"])
def test_catalog_schema_accepts_one_locator_selector(selector):
    document = catalog(
        source(
            serviceId="file-a",
            uri="https://drive.google.com/file/d/file-a/view",
            locateBy=selector,
        )
    )
    location = required(Catalog.model_validate(document).resources["report"].sources)[
        "source"
    ]
    assert location.locate_by == selector
    assert location.model_dump(by_alias=True)["locateBy"] == selector
    Draft202012Validator(Catalog.model_json_schema(by_alias=True)).validate(document)


@pytest.mark.parametrize(
    "locator",
    [
        {"uri": "https://drive.google.com/file/d/file-a/view"},
        {"serviceId": "file-a", "serviceType": "GoogleDrive"},
        {"serviceType": "GoogleDrive", "rootId": "review", "path": "current.txt"},
        {"serviceType": "SharePoint", "driveId": "drive-a", "serviceId": "file-a"},
        {"serviceType": "S3", "bucket": "bucket", "path": "reports/current.csv"},
        {"path": "reports/presentation.qmd"},
        {"uri": "https://example.org/citation"},
    ],
)
def test_single_locator_needs_no_selector_and_round_trips(locator):
    document = catalog(locator)
    model = Catalog.model_validate(document)
    schema = Draft202012Validator(Catalog.model_json_schema(by_alias=True))
    schema.validate(document)
    dumped = model.model_dump(mode="json", by_alias=True)
    schema.validate(dumped)
    assert Catalog.model_validate(dumped) == model


def test_id_only_source_is_listed_and_diagrammed_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(
        GoogleDriveClient,
        "open",
        lambda profile=None, **kw: pytest.fail("authenticated"),
    )
    descriptor = tmp_path / "catalog.json"
    descriptor.write_text(
        json.dumps(catalog({"serviceId": "file-a", "serviceType": "GoogleDrive"}))
    )
    result = CliRunner().invoke(
        app,
        [
            "list",
            str(descriptor),
            "--select",
            "/resources/report/sources/source",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    (row,) = json.loads(result.output)["locations"]
    assert row["location"] == {"serviceType": "GoogleDrive", "serviceId": "file-a"}
    (node,) = [node for node in load_graph(descriptor).nodes if node.kind == "source"]
    assert node.path == "file-a" and node.uri is None


SELECTED_SOURCE = source(serviceId="file-a", locateBy="path")


@pytest.mark.parametrize(
    "document",
    [
        catalog(source(locateBy=[])),
        catalog(source(locateBy=["path"])),
        catalog(source(locateBy="unknown")),
        catalog(source(locateBy={"by": ["path"]})),
        catalog({
            key: value for key, value in SELECTED_SOURCE.items() if key != "path"
        }),
        catalog({"path": "s3://bucket/legacy.csv"}),
        catalog({"uri": "s3://bucket/legacy.csv", "remotePath": None}),
        catalog({"uri": "s3://bucket/legacy.csv", "remote_path": "legacy.csv"}),
        catalog({"serviceId": "file-a"}),
        catalog({"serviceType": "GoogleDrive", "serviceId": " "}),
        catalog(source(serviceId="file-a")),
        catalog({"path": "reports/presentation.qmd", "binding": {"by": ["serviceId"]}}),
        catalog(source(serviceId="file-a", binding={"by": ["path"]})),
        {"targets": {"target": {"path": "target.txt", "locateBy": "uri"}}},
        {
            "resources": {
                "report": {
                    "path": "local/current.txt",
                    "targets": {"target": {"path": "target.txt", "locateBy": "uri"}},
                }
            }
        },
    ],
)
def test_catalog_schema_and_runtime_reject_invalid_source_selector_or_role(document):
    with pytest.raises(ValueError):
        Catalog.model_validate(document)
    validator = Draft202012Validator(Catalog.model_json_schema(by_alias=True))
    assert not validator.is_valid(document)
