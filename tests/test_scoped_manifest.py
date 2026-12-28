import pytest
from expectations import expect, required

from fileroute.descriptor import load, resolve_selection
from fileroute.models import Catalog, Resource, ServiceType
from fileroute.transfer import plan_pull, plan_push


def test_linked_manifest_and_selected_leaf_agree(tmp_path):
    root = tmp_path / "catalog.yaml"
    root.write_text("catalogs:\n  reports:\n    descriptor: reports.yaml\n")
    (tmp_path / "reports.yaml").write_text("""path: out
sources:
  input: {uri: 's3://input/reports/'}
targets:
  review: {uri: 'https://drive.google.com/drive/folders/abc'}
resources:
  report: {path: monthly/report.csv}
  hidden: {path: hidden.txt, sources: {}, targets: {}}
""")
    folder = tmp_path / "out/monthly"
    folder.mkdir(parents=True)
    (folder / "report.csv").touch()
    (folder / "debug.txt").touch()
    for planner in (plan_push, plan_pull):
        (entry,) = planner(root, root=tmp_path)
        assert planner(root, root=tmp_path, selector="reports.report") == (entry,)
        assert entry.route is not None
        assert entry.route.relative == "monthly/report.csv"
    selected = resolve_selection(root, "reports.report")
    assert selected.sources["input"].owner == "reports"
    assert selected.targets["review"].relative == "monthly/report.csv"
    (folder / "report.csv").unlink()
    with pytest.raises(ValueError, match="missing"):
        plan_push(root, root=tmp_path)


def test_empty_map_cannot_be_used_to_escape_outer_scope(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("""sources: {input: {uri: 's3://bucket/reports/'}}
catalogs:
  disabled:
    sources: {}
    resources:
      bad: {path: bad, sources: {input: {uri: 's3://bucket/reports-old/bad'}}}
""")
    with pytest.raises(ValueError, match="outside"):
        plan_pull(path, root=tmp_path, selector="bad")
    path.write_text(
        "path: out\ncatalogs:\n  routes:\n    targets: {out: {uri: 'https://drive.google.com/drive/folders/abc'}}"
    )
    assert expect(load(path).catalogs["routes"], Catalog).path is None
    with pytest.raises(ValueError, match="at least one"):
        plan_push(path, root=tmp_path)


def test_preview_and_migration_keep_literal_s3_keys(tmp_path):
    from fileroute.clients.s3 import S3Client
    from fileroute.descriptor import resolve
    from fileroute.migration import migrate
    from fileroute.resolution import target_address

    descriptor = tmp_path / "legacy.yaml"
    descriptor.write_text("""targets: {archive: {path: 's3://bucket/reports%20v1/'}}
resources:
  report:
    path: local.csv
    targets: {archive: {path: 's3://bucket/reports%20v1/file%20a.csv'}}
""")
    (tmp_path / "local.csv").touch()
    output = tmp_path / "converted.yaml"
    migrate(descriptor, output)
    for catalog in (resolve(load(descriptor)), load(output / descriptor.name)):
        assert catalog.targets is not None
        assert catalog.targets["archive"].uri == "s3://bucket/reports%2520v1/"
        target = target_address(
            required(catalog.resources["report"].targets)["archive"]
        )
        assert S3Client._target_bucket_key(target, exact_file=True) == (
            "bucket",
            "reports%20v1/file%20a.csv",
        )


def test_moved_drive_override_fails_before_upload(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fileroute.clients.googledrive import GoogleDriveClient
    from fileroute.transfer import push

    descriptor = tmp_path / "catalog.yaml"
    # An unscoped alias must not suppress verification of the restricted entry.
    descriptor.write_text("""resources:
  free:
    path: file.csv
    targets: {review: {uri: 'https://drive.google.com/file/d/child/view'}}
catalogs:
  restricted:
    targets: {review: {uri: 'https://drive.google.com/drive/folders/root'}}
    resources:
      report:
        path: file.csv
        targets: {review: {uri: 'https://drive.google.com/file/d/child/view'}}
""")
    (tmp_path / "file.csv").write_text("content")
    client = GoogleDriveClient(auth=Mock(), session=Mock())

    from fileroute.clients.googledrive import FOLDER_MIME, GDriveItem

    def item(id, directory, parent=None):
        return GDriveItem(
            client=client,
            id=id,
            parent_id=parent,
            mime_type=FOLDER_MIME if directory else "text/csv",
        )

    client.get_item = Mock()
    client.get_from_id = Mock()
    client._upload = Mock()

    client.get_item.side_effect = lambda loc: item(
        loc.service_id,
        loc.service_id == "root",
        "elsewhere" if loc.service_id == "child" else None,
    )
    client.get_from_id.return_value = item("elsewhere", True)
    monkeypatch.setattr(GoogleDriveClient, "open", lambda profile=None, **kw: client)
    for selector in (None, "restricted.report"):
        with pytest.raises(ValueError, match="within its named collection"):
            push(plan_push(descriptor, root=tmp_path, selector=selector))
    client._upload.assert_not_called()


def test_aliases_cannot_select_different_output_bytes_from_one_local_file(tmp_path):
    descriptor = tmp_path / "catalog.yaml"
    descriptor.write_text("""resources:
  report:
    path: report.md
    targets:
      first: {uri: 'https://drive.google.com/file/d/id/view', format: docx}
      second: {uri: 'https://drive.google.com/open?id=id', format: md}
""")
    (tmp_path / "report.md").touch()
    with pytest.raises(ValueError, match="Multiple local files"):
        plan_push(descriptor, root=tmp_path)


def test_json_roundtrip_distinguishes_inheritance_and_opt_out():
    from fileroute.descriptor import select
    from fileroute.models import Catalog

    catalog = Catalog.model_validate({
        "sources": {"input": {"uri": "s3://bucket/approved/"}},
        "resources": {
            "inherit": {"path": "one.csv"},
            "skip": {"path": "two.csv", "sources": {}},
        },
    })
    for exclude_none in (True, False):
        restored = Catalog.model_validate_json(
            catalog.model_dump_json(by_alias=True, exclude_none=exclude_none)
        )
        assert set(select(restored, "inherit").sources) == {"input"}
        assert not select(restored, "skip").sources


def test_pull_protects_unselected_sibling(tmp_path):
    descriptor = tmp_path / "catalog.yaml"
    descriptor.write_text("""catalogs: {other: {descriptor: sibling.yaml}}
resources:
  sample:
    path: sibling.yaml
    sources: {input: {uri: 's3://bucket/files/sample.yaml'}}
""")
    (tmp_path / "sibling.yaml").write_text("resources: {}")
    with pytest.raises(ValueError, match="overlaps a descriptor"):
        plan_pull(descriptor, root=tmp_path, selector="sample")


def test_discovery_checks_ancestor_across_link_and_opt_out(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fileroute.clients.s3 import S3Client
    from fileroute.descriptor import save
    from fileroute.discovery import discover_report, discover_resources

    root = tmp_path / "catalog.yaml"
    root.write_text("""sources: {input: {uri: 's3://bucket/approved/'}}
catalogs:
  group:
    sources: {}
    catalogs: {child: {descriptor: child.yaml}}
""")
    child = tmp_path / "child.yaml"
    child.write_text("""path: files
sources:
  input: {uri: 's3://bucket/elsewhere/', resourcePathTemplate: '{filename}.csv'}
""")
    sdk = Mock()
    monkeypatch.setattr(
        S3Client, "open", lambda profile=None, **kw: S3Client(client=sdk)
    )
    for run in (discover_resources, discover_report):
        with pytest.raises(ValueError, match="outside collection prefix"):
            run(root, root=tmp_path, selector="group.child")
    sdk.list_objects_v2.assert_not_called()
    child.write_text(child.read_text().replace("elsewhere", "approved/data"))
    sdk.list_objects_v2.return_value = {
        "Contents": [{"Key": "approved/data/sample.csv"}]
    }
    result = discover_resources(root, root=tmp_path, selector="group.child")
    save(result, tmp_path / "out.yaml")
    (entry,) = plan_pull(tmp_path / "out.yaml", root=tmp_path)
    assert entry.route is not None
    assert [b.uri for b in entry.route.boundaries] == [
        "s3://bucket/approved/",
        "s3://bucket/approved/data/",
    ]


def test_alias_profiles_cannot_depend_on_order(tmp_path):
    descriptor = tmp_path / "catalog.yaml"
    (tmp_path / "file.csv").touch()
    for a, b in (("alpha", "beta"), ("beta", "alpha")):
        descriptor.write_text(f"""resources:
  report:
    path: file.csv
    targets:
      first: {{uri: 'https://drive.google.com/file/d/doc/view', authProfile: {a}}}
      second: {{uri: 'https://drive.google.com/file/d/doc/view', authProfile: {b}}}
""")
        with pytest.raises(ValueError, match="Conflicting authentication"):
            plan_push(descriptor, root=tmp_path)


def test_registered_members_example_matches_both_transfer_plans(tmp_path):
    from pathlib import Path

    descriptor = (
        Path(__file__).parents[1] / "examples/use-cases/registered-members.yaml"
    )
    reports = tmp_path / "build/reports"
    for name in ("public/monthly.csv", "internal/notes.txt", "index.csv", "debug.log"):
        path = reports / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def routes(planner):
        return {
            file.resource: file.route.relative
            for file in planner(descriptor, root=tmp_path, selector="reports")
        }

    assert routes(plan_pull) == {
        "reports.monthly": "public/monthly.csv",
        "reports.notes": "internal/notes.txt",
    }
    assert routes(plan_push) == {
        "reports.monthly": "public/monthly.csv",
        "reports.index": "index.csv",
    }


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same", [True, False])
def test_shared_drive_path_and_id_bind_one_file(tmp_path, monkeypatch, reverse, same):
    from unittest.mock import Mock

    from fileroute.clients.googledrive import GDriveApiFile, GoogleDriveClient
    from fileroute.models import Catalog, Location
    from fileroute.transfer import push

    client = GoogleDriveClient(auth=Mock(), session=Mock())
    item = GDriveApiFile(
        id="id",
        parents=["shared"],
        driveId="shared",
        name="final.csv",
        mimeType="text/csv",
    )
    client.get_file = Mock(return_value=item)
    client.list_children = Mock(return_value=[item])
    client.update_file = Mock()
    monkeypatch.setattr(GoogleDriveClient, "open", lambda profile=None, **kw: client)
    targets = [{"serviceId": "id"}, {"driveId": "shared", "path": "final.csv"}]
    resources = {}
    for i, target in enumerate(reversed(targets) if reverse else targets):
        name = f"file{i}"
        (tmp_path / name).write_text("same" if same else name)
        resources[name] = Resource(
            path=name,
            targets={
                "out": Location.model_validate({
                    "serviceType": ServiceType.GOOGLE_DRIVE,
                    "entityType": "File",
                    **target,
                })
            },
        )
    plan = plan_push(Catalog(resources=resources), root=tmp_path)
    if same:
        assert len(push(plan)) == 1
        client.update_file.assert_called_once()
    else:
        with pytest.raises(ValueError, match="Multiple publications"):
            push(plan)
        client.update_file.assert_not_called()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("alias", [False, True])
def test_missing_sharepoint_child_collision_before_write(
    tmp_path, monkeypatch, reverse, alias
):
    from unittest.mock import Mock

    from fileroute.clients.sharepoint import SharePointClient
    from fileroute.models import Catalog, Location
    from fileroute.transfer import push

    client = SharePointClient(access_token="test", session=Mock())
    folder = Mock(
        drive_id="drive",
        id="folder",
        service_type=ServiceType.SHAREPOINT,
        is_directory=True,
    )
    folder.get_path.side_effect = FileNotFoundError
    client.get_item = Mock(return_value=folder)
    client._upload = Mock()
    client.close = Mock()
    monkeypatch.setattr(SharePointClient, "open", lambda *a, **kw: client)
    resources = {}
    names = ["Result.csv", "result.csv"]
    for i, name in enumerate(reversed(names) if reverse else names):
        local = tmp_path / str(i) / name
        local.parent.mkdir()
        local.write_text(str(i))
        target = Location(
            serviceType=ServiceType.SHAREPOINT,
            driveId="drive",
            entityType="Directory",
            path="docs" if alias and i else None,
            serviceId=None if alias and i else "folder",
        )
        resources[f"file{i}"] = Resource(
            path=local.relative_to(tmp_path).as_posix(), targets={"out": target}
        )
    with pytest.raises(ValueError, match="Multiple"):
        push(plan_push(Catalog(resources=resources), root=tmp_path))
    client._upload.assert_not_called()


def test_s3_literal_key_is_not_a_sharepoint_placeholder(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fileroute.clients.s3 import S3Client
    from fileroute.models import Catalog, Location
    from fileroute.transfer import push

    (tmp_path / "a").write_bytes(b"data")
    key = "your-site-results.json"
    target = Location(serviceType=ServiceType.S3, bucket="reports", path=key)
    sdk = Mock()
    monkeypatch.setattr(S3Client, "open", lambda *a, **kw: S3Client(client=sdk))
    (receipt,) = push(
        plan_push(
            Catalog(resources={"a": Resource(path="a", targets={"s3": target})}),
            root=tmp_path,
        )
    )
    assert receipt.destination == f"s3://reports/{key}"
    assert sdk.upload_file.call_args.args[1:] == ("reports", key)


def test_sharepoint_resource_ids_are_case_sensitive(tmp_path):
    from fileroute.models import Catalog, Location

    (tmp_path / "data").touch()
    targets = {
        f"route{i}": Location(
            serviceType=ServiceType.SHAREPOINT,
            driveId="drive",
            serviceId=name,
            entityType="File",
        )
        for i, name in enumerate(("ID", "id"))
    }
    resource = Resource(path="data", targets=targets)
    assert len(plan_push(Catalog(resources={"r": resource}), root=tmp_path)) == 2
