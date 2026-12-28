"""Graph migration never overwrites inputs or publishes partial output."""

import json
from pathlib import Path

import pytest
from expectations import expect, required
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.descriptor import find, load
from fileroute.migration import migrate
from fileroute.models import Catalog, CatalogLink, Resource
from fileroute.transfer import plan_pull


def test_released_026_catalog_through_cli(tmp_path, monkeypatch):
    """The linked child is byte-for-byte examples/use-cases/profile-identities.yaml at v0.2.6."""
    fixture = Path(__file__).parent / "fixtures/v0.2.6/profile-identities.yaml"
    monkeypatch.chdir(tmp_path)
    child = Path("profiles.yaml")
    child.write_bytes(fixture.read_bytes())
    original = Path("root.yaml")
    original.write_text("""targets:
  - name: published
    path: https://contoso.sharepoint.com/sites/data/Shared%20Documents/Published
    entityType: Directory
catalogs:
  releases:
    descriptor: profiles.yaml
resources:
  private:
    path: private.csv
    targets: []
""")
    root_bytes = original.read_bytes()
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    invoke("migrate", "root.yaml", "new", "--dry-run")
    assert not Path("new").exists()
    invoke("migrate", "root.yaml", "new")
    migrated = "new/root.yaml"
    assert (
        expect(load(migrated).catalogs["releases"], CatalogLink).descriptor
        == "profiles.yaml"
    )
    assert load(migrated).resources["private"].targets == {}
    assert "archive-report" in invoke("list", migrated, "--format", "json")
    selector = "releases.archive-report"
    resolved = json.loads(invoke("resolve", migrated, "--select", selector))
    assert Path(resolved["originDescriptor"]) == tmp_path / "new/profiles.yaml"
    assert (
        resolved["entity"]["sources"]["s3"]["uri"]
        == "s3://example-reports/monthly/archive-report.csv"
    )
    assert set(resolved["effectiveTargets"]) == {"published"}
    Path("artifacts").mkdir()
    Path("artifacts/archive-report.csv").write_bytes(b"report")
    assert "archive-report.csv" in invoke(
        "pull", migrated, "--select", selector, "--dry-run"
    )
    assert "/Published/artifacts/archive-report.csv" in invoke(
        "push", migrated, "--select", selector, "--dry-run"
    )
    assert original.read_bytes() == root_bytes
    assert child.read_bytes() == fixture.read_bytes()


def test_migrate_named_locations_and_custom_metadata_in_linked_graph(tmp_path):
    root = tmp_path / "catalog.yaml"
    root.write_text("""owner: {team: analytics} # retained metadata comment
meta:
  version: 2
catalogs:
  archive:
    descriptor: archive.json
""")
    child = tmp_path / "archive.json"
    child.write_text(
        json.dumps({
            "resources": {
                "report": {
                    "path": "report.csv",
                    "classification": "internal",
                    "sources": [
                        {
                            "name": "working",
                            "uri": "s3://data/report.csv",
                            "custom": [True, None],
                        },
                        {"uri": "s3://backup/report.csv"},
                        {"path": "draft.qmd"},
                    ],
                    "targets": [
                        {
                            "path": "https://drive.google.com/drive/folders/ARCHIVE",
                            "recipient": "team",
                        }
                    ],
                }
            }
        })
    )
    output = tmp_path / "migrated"
    migrate(root, output)
    result = load(output / root.name, resolve_references=True)
    assert result.meta == {"owner": {"team": "analytics"}, "version": 2}
    assert "# retained metadata comment" in (output / root.name).read_text()
    assert isinstance(result.catalogs["archive"], Catalog)
    report = result.catalogs["archive"].resources["report"]
    assert report.meta == {"classification": "internal"}
    assert report.sources
    assert set(report.sources) == {"working", "s3", "local"}
    assert report.sources is not None
    assert report.sources["working"].meta == {"custom": [True, None]}
    assert report.targets is not None
    assert report.targets["googledrive"].meta == {"recipient": "team"}


@pytest.mark.parametrize(
    "data, error",
    [
        (
            {"owner": "new", "meta": {"owner": "old"}},
            r"conflicts with existing meta.owner",
        ),
        (
            {"sources": [{"path": "local", "owner": "new", "meta": {"owner": "old"}}]},
            r"meta.owner",
        ),
        (
            {
                "targets": [
                    {
                        "path": "s3://archive/report",
                        "owner": "new",
                        "meta": {"owner": "old"},
                    }
                ]
            },
            r"meta.owner",
        ),
        ({"basesPath": "wrong"}, r"use 'path'"),
        ({"basepath": "wrong"}, r"use 'path'"),
        ({"targtes": []}, r"resembles descriptor field 'targets'"),
        (
            {"sources": [{"uri": "s3://one/report"}, {"uri": "s3://two/report"}]},
            r"distinct explicit names",
        ),
        ({"sources": [{"uri": "https://example.org/report"}]}, r"add an explicit name"),
        (
            {"sources": [{"name": "Report copy", "path": "report"}]},
            r"Invalid registered name",
        ),
        (
            {"targets": [{"name": "out", "path": "a"}, {"name": "OUT", "path": "b"}]},
            r"Duplicate registered name",
        ),
        (
            {"targets": [{"name": "named", "path": "out", "authPorfile": "profile"}]},
            r"resembles descriptor field 'authProfile'",
        ),
    ],
)
def test_migrate_reports_collisions_and_ambiguous_or_misspelled_fields(
    tmp_path, data, error
):
    source = tmp_path / "catalog.json"
    source.write_text(json.dumps(data))
    original = source.read_bytes()
    output = tmp_path / "migrated"
    with pytest.raises(ValueError, match=error) as exc:
        migrate(source, output, dry_run=True)
    assert str(source) in str(exc.value)
    assert source.read_bytes() == original
    assert not output.exists()


def test_migrate_schema_key_to_profile(tmp_path):
    source = tmp_path / "old.yaml"
    source.write_text("$schema: fileroute-catalog\nresources: {}\n")
    target = tmp_path / "converted"
    migrate(source, target)
    content = (target / source.name).read_text()
    assert "profile: fileroute-catalog" in content
    assert "$schema" in content
    assert required(load(target / source.name).schema_uri).endswith(
        "/fileroute-catalog.schema.json"
    )


def test_migration_preserves_editor_schema(tmp_path):
    source = tmp_path / "catalog.json"
    uri = "https://example.org/catalog.schema.json"
    source.write_text(json.dumps({"$schema": uri, "profile": "custom-catalog"}))
    target = tmp_path / "converted"
    migrate(source, target)
    assert load(target / source.name).schema_uri == uri


def test_shared_graph_migration_preserves_files_and_metadata(tmp_path):
    root = tmp_path / "root.yaml"
    root.write_text(
        "# retained\ncatalogs:\n  - name: left\n    $ref: child.json\n  - name: right\n    $ref: child.json\n"
    )
    child = tmp_path / "child.json"
    child.write_text(
        json.dumps({
            "resources": [
                {
                    "name": "file",
                    "path": "out.csv",
                    "sources": [{"path": "s3://bucket/out.csv"}],
                    "targets": [],
                    "extra": {"owner": "team"},
                }
            ]
        })
    )
    before = {p: p.read_bytes() for p in (root, child)}
    out = tmp_path / "converted"
    report = migrate(root, out, dry_run=True)
    assert len(report) == 2 and not out.exists()
    assert migrate(root, out) == report
    result = load(out / "root.yaml", resolve_references=True)
    for name in ("left.file", "right.file"):
        resource = find(result, name)
        assert isinstance(resource, Resource)
        assert resource.path == "out.csv" and resource.targets == {}
        assert resource.meta["extra"] == {"owner": "team"}
        assert resource.sources is not None
        assert resource.sources["s3"].source_locator() == ("uri", "s3://bucket/out.csv")
    assert "# retained" in (out / "root.yaml").read_text()
    assert all(p.read_bytes() == data for p, data in before.items())
    with pytest.raises(ValueError, match="exists"):
        migrate(root, out)


@pytest.mark.parametrize(
    "children",
    [
        [{"path": "x"}],
        [{"name": "bad.name", "path": "x"}],
        [{"name": "file", "path": "x"}, {"name": "FILE", "path": "y"}],
    ],
)
def test_invalid_names_publish_nothing(tmp_path, children):
    root = tmp_path / "root.json"
    root.write_text(json.dumps({"resources": children}))
    with pytest.raises(ValueError):
        migrate(root, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_cycles_and_failed_publish_leave_no_stage(tmp_path, monkeypatch):
    root = tmp_path / "root.json"
    root.write_text(json.dumps({"catalogs": [{"name": "cycle", "$ref": "root.json"}]}))
    with pytest.raises(ValueError, match="Cyclic"):
        migrate(root, tmp_path / "out")
    root.write_text(json.dumps({"resources": [{"name": "file", "path": "x"}]}))
    monkeypatch.setattr(
        "fileroute.descriptor.load",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("verification failed")),
    )
    with pytest.raises(ValueError, match="verification failed"):
        migrate(root, tmp_path / "out")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["root.json"]


def test_migration_preserves_name_and_link_comments(tmp_path):
    root = tmp_path / "root.yaml"
    root.write_text(
        "catalogs:\n  - name: child # name comment\n    $ref: child.yaml # link comment\n"
    )
    (tmp_path / "child.yaml").write_text(
        "resources:\n  - name: file # resource comment\n    path: x\n"
        "    sources:\n      - path: s3://bucket/x # source URI comment\n"
        "    targets:\n      - path: s3://other/x\n"
    )
    migrate(root, tmp_path / "out")
    text = (tmp_path / "out/root.yaml").read_text()
    assert "# name comment" in text and "# link comment" in text
    child = (tmp_path / "out/child.yaml").read_text()
    assert "# resource comment" in child
    assert any(
        "uri: s3://bucket/x" in line and "# source URI comment" in line
        for line in child.splitlines()
    )
    assert "uri: s3://other/x" in child


@pytest.mark.parametrize(
    "source,locator",
    [
        (
            {"path": "s3://bucket/a%2Fb%25.csv", "remotePath": "a%2Fb%25.csv"},
            ("uri", "s3://bucket/a%252Fb%2525.csv"),
        ),
        (
            {
                "path": "https://drive.google.com/file/d/original/view",
                "binding": {"by": ["serviceId"]},
            },
            ("serviceId", "original"),
        ),
        (
            {
                "path": "a.csv",
                "drive": "My Drive",
                "remotePath": "a.csv",
                "serviceType": "GoogleDrive",
                "serviceId": "old",
                "binding": {"by": ["path"]},
            },
            ("path", "a.csv"),
        ),
        (
            {
                "path": "https://drive.google.com/file/d/original/view",
                "serviceId": "original",
            },
            ("serviceId", "original"),
        ),
        (
            {
                "path": "https://tenant.sharepoint.com/sites/data/Docs/file.csv",
                "driveId": "reviewed-drive",
            },
            ("path", "file.csv"),
        ),
        (
            {
                "uri": "s3://bucket/a%2Fb.csv",
                "serviceId": "bucket:a/b.csv",
                "binding": {"by": ["uri"]},
            },
            ("uri", "s3://bucket/a%2Fb.csv"),
        ),
        (
            {
                "serviceType": "SharePoint",
                "driveId": "reviewed-drive",
                "path": "review.csv",
                "serviceId": "reviewed-item",
                "binding": {"by": ["serviceId"]},
            },
            ("serviceId", "reviewed-item"),
        ),
        (
            {"path": "s3://bucket/file.csv", "binding": None},
            ("uri", "s3://bucket/file.csv"),
        ),
    ],
)
def test_source_migration_preserves_effective_address(tmp_path, source, locator):
    old = tmp_path / "old.json"
    old.write_text(
        json.dumps({"resources": {"file": {"path": "file.csv", "sources": [source]}}})
    )
    output = tmp_path / "out"
    migrate(old, output)
    descriptor = output / old.name
    (converted,) = required(load(descriptor).resources["file"].sources).values()
    (saved,) = json.loads(descriptor.read_text())["resources"]["file"][
        "sources"
    ].values()
    assert "binding" not in saved
    if source.get("binding") is not None:
        assert saved["locateBy"] == locator[0]
    assert converted.source_locator() == locator
    assert converted.remote_path is None
    assert plan_pull(descriptor, root=tmp_path)[0].remote == locator[1]


@pytest.mark.parametrize(
    "source,reason",
    [
        ({"path": "s3://bucket/key?literal"}, "S3 URI delimiters"),
        ({"path": "s3://bucket/a", "remotePath": "b"}, "conflicts"),
        (
            {
                "path": "s3://bucket/a",
                "serviceId": "bucket:a",
                "service_id": "bucket:b",
            },
            "keep one spelling",
        ),
        (
            {"path": "s3://bucket/prefix", "resourcePathTemplate": "{name}.csv"},
            "ambiguous S3 directory",
        ),
        (
            {"path": "local.csv", "binding": {"by": ["path", "serviceId"]}},
            "Legacy binding.by",
        ),
        ({"path": "local.csv", "binding": {"by": ["unknown"]}}, "Legacy binding.by"),
        (
            {"path": "local.csv", "binding": {"by": ["path"], "other": True}},
            "Legacy binding.by",
        ),
        (
            {"path": "local.csv", "binding": {"by": ["path"]}, "locateBy": "path"},
            "Both binding and locateBy",
        ),
    ],
)
def test_ambiguous_source_migration_identifies_physical_source_and_publishes_nothing(
    tmp_path, source, reason
):
    root = tmp_path / "root.json"
    root.write_text(json.dumps({"catalogs": {"child": {"descriptor": "child.json"}}}))
    child = tmp_path / "child.json"
    child.write_text(json.dumps({"path": "local", "sources": [source]}))
    before = child.read_bytes()
    output = tmp_path / "out"
    with pytest.raises(ValueError) as error:
        migrate(root, output)
    assert f"{child}/sources/0:" in str(error.value)
    assert reason in str(error.value)
    assert child.read_bytes() == before and not output.exists()
