"""Metadata reconciliation preserves authored names, paths and publication metadata."""

from contextlib import contextmanager
from pathlib import Path

import pytest
from expectations import required

from fileroute.clients.googledrive import GDriveApiFile, GDriveItem, GoogleDriveClient
from fileroute.descriptor import load, save
from fileroute.discovery import (
    DiscoveryScan,
    ReconcileDiscoveryRequest,
    discover_report,
    reconcile_discovery,
)
from fileroute.models import Catalog, CatalogLink, Location, Resource, ServiceType
from fileroute.transfer import PullEntry, pull


def observed(
    name="brief.docx", *, item_id="file-1", scope="", version="1", parent="folder"
):
    return Resource(
        path=f"data/{name}",
        sources={
            "source": Location.model_validate({
                "uri": f"https://drive.google.com/file/d/{item_id}/view",
                "serviceType": ServiceType.GOOGLE_DRIVE,
                "serviceId": item_id,
                "locateBy": "serviceId",
                "discovery": {
                    "scope": scope,
                    "relativePath": name,
                    "name": Path(name).name,
                    "parents": [parent],
                    "version": version,
                    "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                },
            })
        },
    )


def reconcile(tmp_path, catalog, scans, **kwargs):
    return reconcile_discovery(
        ReconcileDiscoveryRequest(
            catalog=catalog,
            scans=scans,
            descriptor=tmp_path / "catalog.yaml",
            root=tmp_path,
            **kwargs,
        )
    )


def test_stable_identity_preserves_authored_fields_and_reports_simultaneous_changes(
    tmp_path,
):
    original = observed()
    original = original.model_copy(
        update={"path": "reviewed/brief.md", "title": "Reviewed title"}
    )
    assert original.sources is not None
    original.sources["working"] = original.sources.pop("source")
    assert original.sources is not None
    original.sources["working"].meta["custom"] = {"retain": True}
    catalog = Catalog(resources={"stable_term": original})
    fresh = observed("other/renamed.docx", version="2", parent="new-folder")

    report = reconcile(
        tmp_path, catalog, [DiscoveryScan(scope="", resources={"new_name": fresh})]
    )

    assert list(report.catalog.resources) == ["stable_term"]
    resource = report.catalog.resources["stable_term"]
    assert resource.path == "reviewed/brief.md" and resource.title == "Reviewed title"
    assert resource.sources and list(resource.sources) == ["working"]
    assert resource.sources["working"].meta["custom"] == {"retain": True}
    assert report.observations[0].statuses == ["renamed", "moved", "changed"]
    original = required(catalog.resources["stable_term"].sources)["working"]
    assert original.discovery and original.discovery.version == "1"


def test_complete_empty_scan_reports_missing_without_deletion(tmp_path):
    catalog = Catalog(resources={"brief": observed()})
    report = reconcile(tmp_path, catalog, [DiscoveryScan(scope="")])
    assert report.complete and report.observations[0].statuses == ["missing_from_scope"]
    assert report.catalog == catalog


def test_incomplete_scan_never_reports_missing_and_preserves_positive_observations(
    tmp_path,
):
    catalog = Catalog(
        resources={
            "brief": observed(),
            "absent": observed("other.docx", item_id="other"),
        }
    )
    report = reconcile(
        tmp_path,
        catalog,
        [
            DiscoveryScan(
                scope="",
                complete=False,
                error="incomplete listing",
                resources={"brief": observed(version="2")},
            )
        ],
    )
    assert not report.complete and report.errors == ["incomplete listing"]
    statuses = {row.service_id: row.statuses for row in report.observations}
    assert statuses == {"file-1": ["changed"], "other": ["unknown"]}


def test_unchanged_metadata_and_same_name_new_identity(tmp_path):
    catalog = Catalog(resources={"brief": observed()})
    report = reconcile(
        tmp_path,
        catalog,
        [DiscoveryScan(scope="", resources={"renamed_key": observed()})],
    )
    assert report.observations[0].statuses == ["unchanged"]
    with pytest.raises(ValueError, match="already exists"):
        reconcile(
            tmp_path,
            catalog,
            [DiscoveryScan(scope="", resources={"brief": observed(item_id="new")})],
        )


def test_drive_optional_observations_are_retained_without_claiming_content_verification():
    api = GDriveApiFile.model_validate({
        "id": "file",
        "name": "brief.docx",
        "mimeType": "application/octet-stream",
        "parents": ["folder"],
        "version": "12",
        "modifiedTime": "2026-11-16T12:00:00Z",
        "md5Checksum": "provider-md5",
        "sha256Checksum": "provider-sha256",
    })
    item = GDriveItem._from_api_response(
        api, GoogleDriveClient.__new__(GoogleDriveClient)
    )
    assert item.observed_metadata == {
        "name": "brief.docx",
        "mimeType": "application/octet-stream",
        "parents": ["folder"],
        "version": "12",
        "modifiedTime": "2026-11-16T12:00:00Z",
        "md5Checksum": "provider-md5",
        "sha256Checksum": "provider-sha256",
    }
    assert {"version", "modifiedTime", "md5Checksum", "sha256Checksum"} <= set(
        GoogleDriveClient.file_fields
    )


def test_google_metadata_is_optional_and_retained_without_download():
    item = GDriveItem._from_api_response(
        GDriveApiFile(
            id="file",
            name="brief.docx",
            mimeType="application/octet-stream",
            parents=["folder"],
            version="12",
            modifiedTime="2026-11-16T12:00:00Z",
            md5Checksum="a" * 32,
            sha256Checksum="b" * 64,
        ),
        GoogleDriveClient.__new__(GoogleDriveClient),
    )
    assert item.observed_metadata["version"] == "12"
    assert item.observed_metadata["parents"] == ["folder"]
    assert item.observed_metadata["sha256Checksum"] == "b" * 64
    sparse = GDriveItem(
        id="sparse", name="Native", mime_type="application/vnd.google-apps.document"
    )
    assert "version" not in sparse.observed_metadata


def test_report_proposes_linked_owner_write_without_flattening_or_saving(
    tmp_path, monkeypatch
):
    root = Catalog(catalogs={"briefs": CatalogLink(descriptor="briefs.yaml")})
    child = Catalog(
        path="data",
        targets={},
        sources={
            "source": Location(
                uri="https://drive.google.com/drive/folders/folder",
                serviceType=ServiceType.GOOGLE_DRIVE,
                resourcePathTemplate="{name}.docx",
            )
        },
    )
    root_path, child_path = tmp_path / "catalog.yaml", tmp_path / "briefs.yaml"
    save(root, root_path)
    save(child, child_path)
    initial = (root_path.read_bytes(), child_path.read_bytes())
    fake = object()

    @contextmanager
    def clients(*, preflight):
        assert list(preflight) == [(GoogleDriveClient, None)]
        yield lambda service, profile: fake

    monkeypatch.setattr("fileroute.discovery.managed_clients", clients)
    monkeypatch.setattr(
        "fileroute.discovery.lookup_item", lambda client, location: object()
    )
    file = GDriveItem(id="file-1", name="brief.docx", parent_id="folder", version="1")
    from fileroute.item import FileMatch

    monkeypatch.setattr(
        "fileroute.discovery._iter_file_matches",
        lambda root, parser, segments: iter([
            FileMatch(file, "brief.docx", {"name": "brief"})
        ]),
    )
    # Root validation only needs provider and directory identity before traversal.
    monkeypatch.setattr(
        "fileroute.discovery.lookup_item",
        lambda client, location: GDriveItem(
            id="folder", name="Folder", mime_type="application/vnd.google-apps.folder"
        ),
    )
    report = discover_report(root_path, root=tmp_path)

    assert report.complete and list(report.writes) == [child_path]
    assert isinstance(load(root_path).catalogs["briefs"], CatalogLink)
    assert (root_path.read_bytes(), child_path.read_bytes()) == initial
    written = report.writes[child_path]
    assert written.sources is not None
    assert written.sources["source"].resource_path_template == "{name}.docx"
    assert next(iter(written.resources.values())).path == "brief.docx"
    assert report.observations[0].local_path == "data/brief.docx"
    assert list(written.resources) == ["brief-docx"]
    assert report.as_dict()["complete"] is True
    # Applying only the reviewed owner proposal makes the next scan idempotent.
    save(written, child_path)
    repeated = discover_report(root_path, root=tmp_path)
    assert repeated.writes == {}
    assert repeated.observations[0].statuses == ["unchanged"]


def test_move_between_scopes_keeps_original_owner_key_and_local_path(tmp_path):
    prior = observed(scope="left")
    catalog = Catalog(
        catalogs={"left": Catalog(resources={"stable": prior}), "right": Catalog()}
    )
    fresh = observed(scope="right", parent="another-folder")
    report = reconcile(
        tmp_path,
        catalog,
        [
            DiscoveryScan(scope="left"),
            DiscoveryScan(scope="right", resources={"candidate_name": fresh}),
        ],
    )
    assert report.observations[0].statuses == ["moved"]
    assert isinstance(report.catalog.catalogs["left"], Catalog)
    assert list(report.catalog.catalogs["left"].resources) == ["stable"]
    assert isinstance(report.catalog.catalogs["right"], Catalog)
    assert report.catalog.catalogs["right"].resources == {}
    assert isinstance(report.catalog.catalogs["left"], Catalog)
    assert report.catalog.catalogs["left"].resources["stable"].path == prior.path


def test_disappearing_optional_metadata_reports_unknown(tmp_path):
    current = observed()
    fresh = observed()
    assert fresh.sources is not None
    assert fresh.sources["source"].discovery is not None
    fresh.sources["source"].discovery.version = None
    assert fresh.sources is not None
    assert fresh.sources["source"].discovery is not None
    fresh.sources["source"].discovery.model_fields_set.discard("version")
    report = reconcile(
        tmp_path,
        Catalog(resources={"brief": current}),
        [DiscoveryScan(scope="", resources={"brief": fresh})],
    )
    assert report.observations[0].statuses == ["unknown"]


def test_real_drive_item_version_reaches_retained_pull_receipt(tmp_path, monkeypatch):
    from unittest.mock import Mock

    client = Mock()
    client.download_file.return_value = b"original bytes"
    item = GDriveItem(
        client=client,
        id="file",
        name="brief.docx",
        version="42",
        mime_type="application/octet-stream",
    )
    client.get_item.return_value = item

    monkeypatch.setattr(
        "fileroute.clients.base.BaseClient.open", lambda *args, **kw: client
    )
    entry = PullEntry(
        local=tmp_path / "brief.docx",
        remote="https://drive.google.com/file/d/file/view",
        service_type=ServiceType.GOOGLE_DRIVE,
        root=tmp_path,
        location=Location(serviceType=ServiceType.GOOGLE_DRIVE, serviceId="file"),
    )
    (receipt,) = pull((entry,), run_dir=tmp_path / "runs")
    assert receipt.source_version == "42"
    assert receipt.raw_source is not None
    assert receipt.raw_source.read_bytes() == b"original bytes"
    assert receipt.report is not None
    assert '"source_version": "42"' in receipt.report.read_text()


def test_sharepoint_rename_updates_parsed_remote_context_without_changing_authored_processing(
    tmp_path,
):
    def resource(filename):
        source = Location.model_validate({
            "uri": f"https://contoso.sharepoint.com/sites/review/Shared%20Documents/{filename}",
            "path": filename,
            "serviceType": ServiceType.SHAREPOINT,
            "locateBy": "serviceId",
            "serviceId": "same-file",
            "driveId": "same-drive",
            "discovery": {"scope": "", "name": filename, "relativePath": filename},
        })
        return Resource(path="authored/brief.md", sources={"source": source})

    prior = resource("old.docx")
    fresh = resource("renamed.docx")
    report = reconcile(
        tmp_path,
        Catalog(resources={"stable": prior}),
        [DiscoveryScan(scope="", resources={"candidate": fresh})],
    )
    updated = report.catalog.resources["stable"]
    assert updated.path == "authored/brief.md"
    assert updated.sources is not None
    assert updated.sources["source"].path == "renamed.docx"
    assert updated.sources is not None
    assert updated.sources["source"].service_id == "same-file"


def test_inventory_preserves_authored_artifacts_and_publication_choices(tmp_path):
    raw = observed("raw.docx", item_id="existing")
    raw.targets = {}
    catalog = Catalog(
        resources={"raw": raw, "markdown": Resource(path="reviewed.md", format="md")},
        targets={
            "target": Location(path="https://drive.google.com/drive/folders/published")
        },
        meta={"params": {"type": "literal", "steps": ["retained metadata"]}},
    )
    report = reconcile(
        tmp_path,
        catalog,
        [
            DiscoveryScan(
                scope="",
                resources={
                    "renamed": observed("renamed.docx", item_id="existing"),
                    "new": observed("new.docx", item_id="new"),
                },
            )
        ],
    )
    assert set(report.catalog.resources) == {"raw", "markdown", "new"}
    assert report.catalog.resources["raw"].path == "data/raw.docx"
    assert report.catalog.resources["raw"].targets == {}
    assert report.catalog.resources["markdown"] == catalog.resources["markdown"]
    assert report.catalog.meta == catalog.meta
    assert report.catalog.resources["new"].path == "data/new.docx"
    assert report.catalog.resources["new"].targets is None
    assert not (tmp_path / "data").exists()


def test_inventory_keeps_native_google_document_observation_without_declaring_conversion(
    tmp_path,
):
    native = observed("Native document")
    assert native.sources is not None
    required(
        native.sources["source"].discovery
    ).mime_type = "application/vnd.google-apps.document"
    report = reconcile(
        tmp_path, Catalog(), [DiscoveryScan(scope="", resources={"native": native})]
    )
    assert report.catalog.resources == {"native": native}
    assert report.catalog.resources["native"].path == "data/Native document"
    assert not (tmp_path / "data").exists()


def test_inventory_rejects_duplicate_acquisition_paths_before_writes(tmp_path):
    scan = DiscoveryScan(
        scope="",
        resources={
            "one": observed("same.docx"),
            "two": observed("same.docx", item_id="other"),
        },
    )
    with pytest.raises(ValueError, match="Duplicate discovery destination"):
        reconcile(tmp_path, Catalog(), [scan])
    assert list(tmp_path.iterdir()) == []


def test_remote_captures_survive_local_resolution_after_ancestor_rename(tmp_path):
    from fileroute.descriptor import resolve

    prior = observed("Review/brief.docx", parent="folder")
    prior.path_properties = {"stage": "Review"}
    fresh = observed("Ready/brief.docx", parent="folder")
    fresh.path_properties = {"stage": "Ready"}
    report = reconcile(
        tmp_path,
        Catalog(resourcePathTemplate="{stage}/{filename}", resources={"brief": prior}),
        [DiscoveryScan(scope="", resources={"new_path": fresh})],
    )
    assert report.observations[0].statuses == ["moved"]
    brief = resolve(report.catalog).resources["brief"]
    assert brief.path == prior.path
    assert (
        brief.path_properties
        == report.observations[0].path_properties
        == {"stage": "Ready"}
    )


def test_report_compares_previous_complete_inventory_without_writing(
    tmp_path, monkeypatch
):
    path = tmp_path / "catalog.yaml"
    path.write_text(
        "path: local\ntargets: {}\nsources:\n  source:\n    uri: https://drive.google.com/drive/folders/root\n    resourcePathTemplate: '{stage}/{filename}'\n"
    )
    scans = iter([
        [DiscoveryScan(scope="", resources={"file": observed("Review/brief.docx")})],
        [DiscoveryScan(scope="", resources={"file": observed("Ready/brief.docx")})],
        [DiscoveryScan(scope="", complete=False, error="interrupted")],
        [DiscoveryScan(scope="")],
    ])
    monkeypatch.setattr("fileroute.discovery._scan_sources", lambda *args: next(scans))
    first = discover_report(path, root=tmp_path)
    moved = discover_report(path, root=tmp_path, previous=first.inventory)
    assert moved.observations[0].statuses == ["moved"]
    partial = discover_report(path, root=tmp_path, previous=moved.inventory)
    assert not partial.complete and partial.inventory is None
    assert all(not row.observed for row in partial.observations)
    absent = discover_report(path, root=tmp_path, previous=moved.inventory)
    assert absent.observations[0].statuses == ["missing_from_scope"]
    assert absent.inventory is not None
    assert absent.inventory.files == []


@pytest.mark.parametrize("scope", [{"drive": "Reviews"}, {"driveId": "drive-root"}])
def test_previous_inventory_tracks_a_replacement_at_the_same_scoped_path(
    tmp_path, monkeypatch, scope
):
    root_address = Location(
        serviceType=ServiceType.GOOGLE_DRIVE,
        drive="Reviews",
        path="Review",
        resourcePathTemplate="{filename}.docx",
    )
    scanned_root = Location(
        serviceType=ServiceType.GOOGLE_DRIVE,
        serviceId="folder",
        path="Review",
        driveId="drive-root",
        rootId="drive-root",
        locateBy="serviceId",
    )
    authored = Location(
        serviceType=ServiceType.GOOGLE_DRIVE, path="Review/brief.docx", **scope
    )
    uncovered = authored.model_copy(update={"path": "Other/report.docx"})
    skipped = authored.model_copy(update={"path": "Review/skipped.csv"})
    path = tmp_path / "catalog.yaml"
    save(
        Catalog(
            path="data",
            targets={},
            sources={"source": root_address},
            resources={
                "authored": Resource(
                    path="reviewed/brief.md", sources={"source": authored}
                ),
                "uncovered": Resource(
                    path="reviewed/report.md", sources={"source": uncovered}
                ),
                "skipped": Resource(
                    path="reviewed/skipped.csv", sources={"source": skipped}
                ),
            },
        ),
        path,
    )
    before = path.read_bytes()

    def scan(item_id):
        resource = observed(item_id=item_id)
        assert resource.sources is not None
        resource.sources["source"].root_id = "folder"
        assert resource.sources is not None
        resource.sources["source"].path = "brief.docx"
        return [
            DiscoveryScan(
                scope="", resources={"candidate": resource}, root=scanned_root
            )
        ]

    scans = iter([scan("before"), scan("replacement")])
    monkeypatch.setattr("fileroute.discovery._scan_sources", lambda *args: next(scans))
    first = discover_report(path, root=tmp_path)
    second = discover_report(path, root=tmp_path, previous=first.inventory)
    rows = {row.resource: row for row in second.observations}
    assert len(second.observations) == len(rows) == 3
    assert rows["uncovered"].statuses == ["unknown"]
    assert rows["skipped"].statuses == ["unknown"]
    assert rows["authored"].statuses == ["changed"]
    assert rows["authored"].service_id == "replacement"
    assert second.catalog.resources is not None
    source = required(second.catalog.resources["authored"].sources)["source"]
    assert source.source_locator() == ("path", "Review/brief.docx")
    assert source.drive == scope.get("drive") and source.drive_id == scope.get(
        "driveId"
    )
    assert source.root_id is None
    assert second.catalog.resources["authored"].path == "reviewed/brief.md"
    assert path.read_bytes() == before


def test_sharepoint_inventory_keeps_same_item_id_distinct_across_drives(
    tmp_path, monkeypatch
):
    def make_source(drive, filename):
        return Location.model_validate({
            "serviceType": ServiceType.SHAREPOINT,
            "serviceId": "same-item",
            "driveId": drive,
            "path": filename,
            "uri": "https://tenant.sharepoint.com/:w:/r/unparsed",
            "locateBy": "serviceId",
            "discovery": {"relativePath": filename, "name": filename, "version": "1"},
        })

    scopes = {
        drive: Catalog(
            path=drive,
            targets={},
            sources={
                "source": Location(
                    serviceType=ServiceType.SHAREPOINT,
                    serviceId="root",
                    driveId=drive,
                    resourcePathTemplate="{filename}",
                )
            },
            resources={
                "authored": Resource(
                    path=f"reviewed/{drive}.md",
                    sources={"source": make_source(drive, "old.docx")},
                )
            },
        )
        for drive in ("first", "second")
    }
    descriptor = tmp_path / "catalog.yaml"
    save(Catalog.model_validate({"catalogs": scopes}), descriptor)

    def scans(first, second):
        return [
            DiscoveryScan(
                scope=drive,
                root=required(catalog.sources)["source"],
                resources={
                    "candidate": Resource(
                        path=f"{drive}/{filename}",
                        sources={"source": make_source(drive, filename)},
                    )
                },
            )
            for (drive, catalog), filename in zip(
                scopes.items(), (first, second), strict=True
            )
        ]

    responses = iter([scans("old.docx", "old.docx"), scans("new.docx", "old.docx")])
    monkeypatch.setattr(
        "fileroute.discovery._scan_sources", lambda *args: next(responses)
    )
    first = discover_report(descriptor, root=tmp_path)
    second = discover_report(descriptor, root=tmp_path, previous=first.inventory)
    assert {row.drive_id: row.statuses for row in second.observations} == {
        "first": ["renamed"],
        "second": ["unchanged"],
    }
    assert second.catalog.catalogs is not None
    assert isinstance(second.catalog.catalogs["first"], Catalog)
    assert (
        required(second.catalog.catalogs["first"].resources["authored"].sources)[
            "source"
        ].path
        == "new.docx"
    )


@pytest.mark.parametrize("selected", [True, False])
def test_move_between_bound_collections_requires_reassignment(tmp_path, selected):
    catalog = Catalog(
        catalogs={
            name: Catalog(
                sources={
                    "source": Location(
                        uri=f"https://drive.google.com/drive/folders/{name}",
                        resourcePathTemplate="{filename}",
                    )
                }
            )
            for name in ("left", "right")
        }
    )
    assert isinstance(catalog.catalogs["left"], Catalog)
    catalog.catalogs["left"].resources["stable"] = observed(scope="left")
    scans = [
        DiscoveryScan(
            scope="right", resources={"copy": observed(scope="right", parent="right")}
        )
    ]
    if not selected:
        scans.append(DiscoveryScan(scope="left"))
    with pytest.raises(ValueError, match="outside"):
        reconcile(tmp_path, catalog, scans)
    assert isinstance(catalog.catalogs["right"], Catalog)
    assert not catalog.catalogs["right"].resources


@pytest.mark.parametrize("persist", [True, False])
def test_narrowed_template_has_same_coverage_after_write(
    tmp_path, monkeypatch, persist
):
    path = tmp_path / "catalog.yaml"
    path.write_text("""path: local
sources:
  source:
    uri: https://drive.google.com/drive/folders/root
    resourcePathTemplate: '{stage}/{filename}'
""")
    scans = iter([
        [DiscoveryScan(scope="", resources={"file": observed("Review/brief.docx")})],
        [DiscoveryScan(scope="")],
    ])
    monkeypatch.setattr("fileroute.discovery._scan_sources", lambda *args: next(scans))
    first = discover_report(path, root=tmp_path)
    if persist:
        save(first.writes[path], path)
    path.write_text(path.read_text().replace("{stage}", "Ready"))
    second = discover_report(path, root=tmp_path, previous=first.inventory)
    assert second.observations[0].statuses == ["unknown"]
