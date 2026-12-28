"""Local artifacts compose independently of physical descriptor and provider paths."""

import json

import pytest
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.descriptor import load, resolve, select
from fileroute.diagram import build_graph
from fileroute.migration import migrate
from fileroute.models import Catalog, Location, Resource
from fileroute.transfer import plan_pull, plan_push


def test_shared_link_keeps_its_authored_paths_under_each_parent(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    child = config / "child.yaml"
    child.write_text("""path: raw
resources:
  survey:
    path: raw/42.csv
    sources:
      upstream: {uri: "s3://archive/input.csv"}
""")
    root = config / "catalog.yaml"
    root.write_text("""path: build
catalogs:
  east:
    path: east
    pathTemplate: "raw/raw/{survey:d}.csv"
    targets:
      publish: {path: "https://example.sharepoint.com/sites/dev/Docs"}
    catalogs:
      data: {descriptor: child.yaml}
  west:
    path: west
    catalogs:
      data: {descriptor: child.yaml}
""")
    original = child.read_bytes()
    document = load(root, resolve_references=True)
    east = select(document, "east.data.survey")
    assert isinstance(east.model, Resource)
    assert east.model.path == "raw/42.csv"
    assert east.effective_path == "build/east/raw/raw/42.csv"
    assert (
        select(document, "west.data.survey").effective_path
        == "build/west/raw/raw/42.csv"
    )
    assert east.entry.origin_descriptor == child
    location = select(
        document, "$.catalogs.east.catalogs.data.resources.survey.sources.upstream"
    )
    assert location.effective_path is None
    assert isinstance(location.model, Location)
    assert location.model.uri == "s3://archive/input.csv"
    assert {
        node.path for node in build_graph(document).nodes if node.kind == "resource"
    } == {east.effective_path, "build/west/raw/raw/42.csv"}
    result = CliRunner().invoke(
        app, ["resolve", str(root), "--select", "east.data.survey"]
    )
    assert result.exit_code == 0, result.output
    resolved = json.loads(result.stdout)
    assert resolved["effectivePath"] == east.effective_path
    assert resolved["artifactPath"] == "raw/42.csv"
    assert resolved["entity"]["pathProperties"] == {"survey": 42}
    assert child.read_bytes() == original
    (pull,) = plan_pull(root, root=tmp_path, selector="east.data.survey")
    assert pull.local == tmp_path / east.effective_path
    pull.local.parent.mkdir(parents=True)
    pull.local.write_text("survey")
    (push,) = plan_push(root, root=tmp_path, selector="east.data.survey")
    assert push.local == pull.local
    assert (
        push.destination
        == "https://example.sharepoint.com/sites/dev/Docs/raw/raw/42.csv"
    )


@pytest.mark.parametrize(
    "path", ["../escape.csv", "/absolute.csv", "C:/escape.csv", "s3://archive/remote"]
)
def test_artifact_transfers_require_relative_local_paths(tmp_path, path):
    descriptor = tmp_path / "catalog.json"
    descriptor.write_text(
        json.dumps({
            "path": "build",
            "resources": {
                "file": {"path": path, "sources": {"src": {"uri": "s3://archive/file"}}}
            },
        })
    )
    with pytest.raises(ValueError, match="relative local artifact path"):
        plan_pull(descriptor, root=tmp_path)


def test_migrate_rebases_legacy_artifacts_in_linked_catalogs(tmp_path):
    root = tmp_path / "root.yaml"
    root.write_text("path: build\ncatalogs:\n  linked: {descriptor: child.yaml}\n")
    child = tmp_path / "child.yaml"
    child.write_text("""path: build/survey
resourcePathTemplate: "{year:d}.csv"
resources:
  report:
    path: build/survey/2026.csv
    sources: {draft: {path: drafts/report.csv}}
""")
    out = tmp_path / "migrated"
    migrate(root, out, input_paths="working-root")
    migrated = load(out / root.name, resolve_references=True)
    row = select(migrated, "linked.report")
    assert isinstance(row.model, Resource)
    assert row.model.path == "2026.csv"
    assert row.effective_path == "build/survey/2026.csv"
    assert row.model.sources is not None
    assert isinstance(row.model, Resource)
    assert row.model.sources["draft"].path == "drafts/report.csv"
    assert isinstance(migrated.catalogs["linked"], Catalog)
    assert migrated.catalogs["linked"].path == "survey"
    assert load(child).resources["report"].path == "build/survey/2026.csv"
    child.write_text("resources:\n  report: {path: outside.csv}\n")
    with pytest.raises(ValueError, match="outside parent catalog"):
        migrate(root, tmp_path / "invalid", input_paths="working-root")
    assert not (tmp_path / "invalid").exists()


@pytest.mark.parametrize("absolute", ["/archive", "C:/archive", "drive://archive"])
def test_absolute_templates_keep_the_full_metadata_path(absolute):
    catalog = Catalog(
        path="data",
        resourcePathTemplate=absolute + "/{year:d}/{file}.csv",
        catalogs={
            "survey": Catalog(
                path="nested",
                resources={"report": Resource(path=absolute + "/2026/report.csv")},
            )
        },
    )
    resolved = resolve(catalog)
    assert isinstance(resolved.catalogs["survey"], Catalog)
    resource = resolved.catalogs["survey"].resources["report"]
    assert resource.path_properties == {"year": 2026, "file": "report"}
    assert select(resolved, "report").effective_path == resource.path


def test_catalog_base_path_alias_in_cli_and_saved_output(tmp_path):
    root = tmp_path / "catalog.yaml"
    root.write_text("basePath: data\ncatalogs: {archive: {basePath: old}}\n")
    runner = CliRunner()
    args = ["update", "--descriptor", str(root), "--select", "archive"]
    before = root.read_bytes()
    assert (
        runner.invoke(app, [*args, "--basePath", "new", "--path", "other"]).exit_code
        != 0
    )
    assert root.read_bytes() == before
    result = runner.invoke(app, [*args, "--basePath", "new", "--path", "new"])
    assert result.exit_code == 0, result.output
    assert "basePath" not in root.read_text()
    assert select(load(root), "archive").effective_path == "data/new"
    with pytest.raises(ValueError, match="must agree"):
        Catalog.model_validate({"basePath": "archive", "path": "different"})


def test_migrate_keeps_parent_relative_paths_under_base_path_including_links(tmp_path):
    root = tmp_path / "root.yaml"
    root.write_text("""basePath: data
catalogs:
  modern:
    basePath: surveys
    path: surveys
    catalogs: {linked: {descriptor: linked.yaml}}
""")
    child = tmp_path / "linked.yaml"
    child.write_text("""path: monthly
resourcePathTemplate: "{year:d}.csv"
resources: {report: {path: 2026.csv}}
""")
    expected = "data/surveys/monthly/2026.csv"
    out = tmp_path / "converted"
    migrate(root, out)
    for entry in (root, out / root.name):
        selection = select(resolve(load(entry, resolve_references=True)), "report")
        assert selection.effective_path == expected
        assert isinstance(selection.model, Resource)
        assert selection.model.path == "2026.csv"
        assert isinstance(selection.model, Resource)
        assert selection.model.path_properties == {"year": 2026}
    assert "basePath" not in (out / root.name).read_text()
    assert load(out / child.name).resources["report"].path == "2026.csv"


def test_migration_requires_explicit_ambiguous_path_semantics(tmp_path):
    root = tmp_path / "catalog.yaml"
    root.write_text("path: docs\nresources: {r: {path: docs/report.csv}}\n")
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="--input-paths"):
        migrate(root, out, dry_run=True)
    migrate(root, out, input_paths="parent-relative")
    assert (
        select(load(out / root.name), "r").effective_path
        == select(load(root), "r").effective_path
        == "docs/docs/report.csv"
    )
