"""Exact addresses for keyed entities and locations."""

import json

import pytest
from expectations import expect, required
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.descriptor import find, load, resolve_selection, save, walk
from fileroute.models import Catalog, Location, Resource, ServiceType


def document():
    return Catalog(
        catalogs={
            "docs": Catalog(
                resources={
                    "report": Resource(
                        path="report.csv",
                        targets={"target": Location(path="s3://bucket/report.csv")},
                    )
                }
            )
        }
    )


@pytest.mark.parametrize(
    "address",
    [
        "docs.report",
        "report",
        "$.catalogs.docs.resources.report",
        "catalogs.docs.resources.report",
        ".catalogs.docs.resources.report",
        "$['catalogs']['docs']['resources']['report']",
        "/catalogs/docs/resources/report",
    ],
)
def test_exact_selector(address):
    assert expect(find(document(), address), Resource).path == "report.csv"


@pytest.mark.parametrize(
    "address",
    [
        "$.catalogs[*]",
        "$.catalogs[0]",
        "$.catalogs.docs.resources.report.targets.target.sources.source",
        "$.catalogs.docs.resources.report.path",
    ],
)
def test_unsupported_queries(address):
    with pytest.raises(ValueError):
        find(document(), address)


@pytest.mark.parametrize("field", ["sources", "targets"])
def test_location_keys_are_registered_and_casefold_collisions_fail(field):
    with pytest.raises(ValueError, match="Duplicate registered name"):
        Catalog.model_validate({
            field: {"remote": {"path": "input"}, "REMOTE": {"path": "output"}}
        })


def test_location_traversal_uses_stable_names(tmp_path):
    path = tmp_path / "catalog.yaml"
    report = Resource(
        path="report.csv",
        sources={
            "vendor-drive": Location(
                path="report.csv", driveId="drive", serviceType=ServiceType.SHAREPOINT
            ),
            "draft": Location(path="draft.qmd"),
        },
    )
    save(Catalog(resources={"report": report}), path)
    address = "resources.report.sources.vendor-drive"
    for selector in (
        address,
        "$.resources.report.sources['vendor-drive']",
        "/resources/report/sources/vendor-drive",
    ):
        assert (
            expect(find(load(path), selector, kind=Location), Location).path
            == "report.csv"
        )
    result = CliRunner().invoke(
        app, ["list", str(path), "--select", address, "--format", "json"]
    )
    assert result.exit_code == 0, result.output
    (location,) = json.loads(result.output)["locations"]
    assert location["jsonPointer"] == "/resources/report/sources/vendor-drive"
    assert location["jsonPath"] == '$.resources.report.sources["vendor-drive"]'
    with pytest.raises(ValueError, match="use exact registered keys"):
        find(load(path), "$.resources.report.sources[0]")


def test_locations_and_cli_edits(tmp_path):
    path = tmp_path / "root.yaml"
    save(document(), path)
    address = "catalogs.docs.resources.report.targets.target"
    result = CliRunner().invoke(
        app,
        [
            "update",
            "--descriptor",
            str(path),
            "--select",
            address,
            "--bucket",
            "new-bucket",
        ],
    )
    assert result.exit_code == 0, result.output
    assert expect(find(load(path), address), Location).bucket == "new-bucket"
    assert list(walk(load(path)))[1].json_path == "$.catalogs.docs.resources.report"
    result = CliRunner().invoke(
        app, ["list", str(path), "--select", address, "--format", "json"]
    )
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.output)["locations"]) == 1


def test_add_under_keyed_parent(tmp_path):
    path = tmp_path / "root.yaml"
    save(Catalog(catalogs={"docs": Catalog()}), path)
    result = CliRunner().invoke(
        app,
        [
            "add",
            "guide",
            "--descriptor",
            str(path),
            "--parent",
            "docs",
            "--path",
            "guide.docx",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (
        expect(load(path).catalogs["docs"], Catalog).resources["guide"].path
        == "guide.docx"
    )


def test_selected_resolution_writes_only_origin(tmp_path):
    child = tmp_path / "child.yaml"
    child.write_text(
        "resources:\n  report:\n    path: report.csv\n    targets:\n      target:\n        path: s3://bucket/report.csv\n"
    )
    root = tmp_path / "root.yaml"
    root.write_text("catalogs:\n  external:\n    descriptor: child.yaml\n")
    before = root.read_bytes()
    result = resolve_selection(root, "external.report", write=True)
    assert result.entry.origin_descriptor == child
    assert (
        required(load(child).resources["report"].targets)["target"].bucket == "bucket"
    )
    assert root.read_bytes() == before
    edit = CliRunner().invoke(
        app,
        [
            "update",
            "--descriptor",
            str(root),
            "--select",
            "external.report",
            "--title",
            "new",
        ],
    )
    assert edit.exit_code != 0 and "descriptor link" in edit.output


def test_selected_resolution_keeps_inheritance_out_of_child(tmp_path):
    path = tmp_path / "root.yaml"
    save(
        Catalog(
            targets={"target": Location(path="s3://bucket/root/")},
            resources={"file": Resource(path="file.csv")},
        ),
        path,
    )
    result = resolve_selection(path, "file", write=True)
    assert result.effective_targets["target"].bucket == "bucket"
    assert load(path).resources["file"].targets is None


def test_selected_location_does_not_resolve_unrelated_targets(tmp_path, monkeypatch):
    path = tmp_path / "root.yaml"
    save(
        Catalog(
            resources={
                "file": Resource(
                    path="x",
                    sources={"source": Location(path="local.qmd")},
                    targets={"target": Location(path="unresolved-remote-target")},
                )
            }
        ),
        path,
    )
    monkeypatch.setattr(
        "fileroute.descriptor.client_class_for",
        lambda _: pytest.fail("unrelated provider lookup"),
    )
    result = resolve_selection(path, "$.resources.file.sources.source", online=True)
    assert isinstance(result.model, Location)
    assert result.model.path == "local.qmd"
    assert result.effective_targets == {}


def test_scoped_catalog_write_keeps_nested_links(tmp_path):
    child = tmp_path / "child.yaml"
    child.write_text("catalogs:\n  nested:\n    descriptor: leaf.yaml\n")
    leaf = tmp_path / "leaf.yaml"
    leaf.write_text(
        "resources:\n  file:\n    path: x\n    targets:\n      target:\n        path: s3://bucket/x\n"
    )
    root = tmp_path / "root.yaml"
    root.write_text("catalogs:\n  external:\n    descriptor: child.yaml\n")
    before = leaf.read_bytes()
    resolve_selection(root, "external", write=True)
    assert leaf.read_bytes() == before
    assert "descriptor: leaf.yaml" in child.read_text()


def test_registered_names_take_precedence_over_rootless_address():
    model = Catalog(
        catalogs={
            "catalogs": Catalog(resources={"foo": Resource(path="x")}),
            "foo": Catalog(path="y"),
        }
    )
    assert expect(find(model, "catalogs.foo"), Resource).path == "x"
    assert expect(find(model, "$.catalogs.foo"), Catalog).path == "y"


def test_selected_online_write_reuses_verified_metadata(tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "root.yaml"
    save(
        Catalog(
            resources={
                "file": Resource(
                    path="x", targets={"target": Location(path="s3://bucket/x")}
                )
            }
        ),
        path,
    )
    calls = []
    monkeypatch.setattr(
        "fileroute.clients.base.BaseClient.open",
        lambda *a, **kw: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        "fileroute.descriptor.resolve_online",
        lambda location, client: calls.append(location.path) or location,
    )
    resolve_selection(path, "file", online=True, write=True)
    assert calls == ["s3://bucket/x"]
