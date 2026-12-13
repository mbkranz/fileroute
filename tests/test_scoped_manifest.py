import pytest

from fileroute.descriptor import load, resolve_selection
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
    assert load(path).catalogs["routes"].path is None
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
        assert catalog.targets["archive"].uri == "s3://bucket/reports%2520v1/"
        target = target_address(catalog.resources["report"].targets["archive"])
        assert S3Client._target_bucket_key(target, exact_file=True) == (
            "bucket",
            "reports%20v1/file%20a.csv",
        )


def test_moved_drive_override_fails_before_upload(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from fileroute.clients.googledrive import GoogleDriveClient
    from fileroute.models import ServiceType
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
    client = Mock()

    def item(id, directory, parent=None):
        return SimpleNamespace(
            id=id,
            service_type=ServiceType.GOOGLE_DRIVE,
            is_directory=directory,
            parent_id=parent,
        )

    client.get_from_location.side_effect = lambda loc: item(
        loc.service_id,
        loc.service_id == "root",
        "elsewhere" if loc.service_id == "child" else None,
    )
    client.get_from_id.return_value = item("elsewhere", True)
    monkeypatch.setattr(GoogleDriveClient, "build_default", lambda: client)
    for selector in (None, "restricted.report"):
        with pytest.raises(ValueError, match="within its named collection"):
            push(plan_push(descriptor, root=tmp_path, selector=selector))
    client.upload_to_file.assert_not_called()
    client.upload_to_location.assert_not_called()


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
    from fileroute.discovery import discover_resources, discover_report
    from fileroute.descriptor import save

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
    monkeypatch.setattr(S3Client, "build_default", lambda: S3Client(client=sdk))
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
