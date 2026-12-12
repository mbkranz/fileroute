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
    descriptor.write_text("""targets: {review: {uri: 'https://drive.google.com/drive/folders/root'}}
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
    with pytest.raises(ValueError, match="within its named collection"):
        push(plan_push(descriptor, root=tmp_path))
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
