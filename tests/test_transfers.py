"""End-to-end planning and dispatch without authentication or network I/O."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.clients._publication import BoundUpload
from fileroute.descriptor import load, save, select
from fileroute.models import Catalog, Location, Resource, ServiceType
from fileroute.transfer import plan_pull, plan_push, pull, push

REMOTE = "https://tenant.sharepoint.com/sites/dev/Docs"


def descriptor(tmp_path, **kwargs):
    path = tmp_path / "config/catalog.yaml"
    save(Catalog(**kwargs), path)
    return path


def test_shared_resource_uses_selected_registration(tmp_path):
    resource = Resource(path="data.csv")
    catalog = Catalog(
        catalogs={
            name: Catalog(
                path=name,
                resources={"data": resource},
                targets={
                    "out": Location.model_validate({
                        "uri": f"{REMOTE}/{name}",
                        "entity_type": "Directory",
                    })
                },
            )
            for name in ("first", "second")
        }
    )
    (tmp_path / "second").mkdir()
    (tmp_path / "second/data.csv").touch()
    for selector in (
        "second.data",
        "/catalogs/second/resources/data",
        "$.catalogs.second.resources.data",
    ):
        assert select(catalog, selector).effective_path == "second/data.csv"
        (entry,) = plan_push(catalog, selector=selector, root=tmp_path)
        assert entry.destination == REMOTE + "/second/data.csv"


def test_targets_inherit_override_and_opt_out(tmp_path):
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    for name in ("one.docx", "sub/two.docx", "three.docx", "private.docx"):
        (out / name).write_text("artifact")
    path = descriptor(
        tmp_path,
        path="out",
        targets={"target": Location(path=REMOTE)},
        resources={
            "entry0": Resource(
                title="one",
                path="one.docx",
                sources={"source": Location(path="one.qmd")},
            ),
            "entry1": Resource(
                title="renamed",
                path="three.docx",
                targets={"target": Location(path=REMOTE + "/renamed.docx")},
            ),
            "entry2": Resource(title="private", path="private.docx", targets={}),
        },
        catalogs={
            "nested": Catalog(
                title="nested", resources={"two": Resource(path="sub/two.docx")}
            )
        },
    )
    plan = plan_push(path, root=tmp_path)
    assert plan_push(load(path), root=tmp_path) == plan
    with pytest.raises(ValueError, match="resolve_references"):
        plan_push(
            Catalog.model_validate({
                "catalogs": {"linked": {"descriptor": "other.yaml"}}
            }),
            root=tmp_path,
        )
    assert [entry.destination for entry in plan] == [
        REMOTE + "/one.docx",
        REMOTE + "/renamed.docx",
        REMOTE + "/sub/two.docx",
    ]


def test_nearest_target_mapping_replaces_ancestors_and_meta_is_inert(tmp_path):
    for filename in ("default.csv", "nearest.csv", "hidden.csv", "override.csv"):
        (tmp_path / filename).write_text("data")
    path = descriptor(
        tmp_path,
        targets={"publish": Location(path=REMOTE + "/parent")},
        resources={"default": Resource(path="default.csv", targets=None)},
        catalogs={
            "nearest": Catalog(
                targets={"publish": Location(path=REMOTE + "/parent/child")},
                resources={"file": Resource(path="nearest.csv", meta={"targets": {}})},
            ),
            "disabled": Catalog(
                targets={},
                resources={
                    "hidden": Resource(path="hidden.csv", targets=None),
                    "override": Resource(
                        path="override.csv",
                        targets={
                            "publish": Location(path=REMOTE + "/parent/other.csv")
                        },
                    ),
                },
            ),
        },
    )
    entries = plan_push(path, root=tmp_path)
    assert {entry.local.name: entry.destination for entry in entries} == {
        "default.csv": REMOTE + "/parent/default.csv",
        "nearest.csv": REMOTE + "/parent/child/nearest.csv",
        "override.csv": REMOTE + "/parent/other.csv",
    }


def test_pull_uses_the_location_address_and_requires_one_source(tmp_path):
    # Identifier and custom properties do not determine the provider or location.
    sources = {
        "sharepoint": Location(
            uri="s3://bucket/report",
            meta={"uri": "s3://other/pretend", "serviceType": "SharePoint"},
        )
    }
    resource = Resource(path="report", sources=sources)
    path = descriptor(tmp_path, resources={"report": resource})
    (entry,) = plan_pull(path, root=tmp_path, selector="report")
    assert entry.remote == "s3://bucket/report"
    assert entry.service_type == "S3"
    assert resource.sources is not None
    resource.sources["draft"] = Location(path="draft.qmd")
    path = descriptor(tmp_path, resources={"report": resource})
    with pytest.raises(ValueError, match="requires exactly one source"):
        plan_pull(path, root=tmp_path, selector="report")


def test_multiple_targets_and_folder_target(tmp_path):
    (tmp_path / "guide.docx").write_text("artifact")
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="guide.docx",
                targets={
                    "primary": Location(path=REMOTE, entityType="Directory"),
                    "secondary": Location(path=REMOTE + "/copy.docx"),
                },
            )
        },
    )
    assert [entry.destination for entry in plan_push(path, root=tmp_path)] == [
        REMOTE + "/guide.docx",
        REMOTE + "/copy.docx",
    ]


def test_push_never_uses_provenance_as_destination(tmp_path):
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="file", sources={"source": Location(uri=REMOTE + "/source")}
            )
        },
    )
    with pytest.raises(ValueError, match="targets"):
        plan_push(path, root=tmp_path)


@pytest.mark.parametrize(
    "kind",
    ["escape", "parent_symlink", "collision", "unsupported", "query", "oversized"],
)
def test_push_preflight_rejects_bad_plan(tmp_path, kind, monkeypatch):
    (tmp_path / "file").write_text("one")
    (tmp_path / "other").write_text("two")
    resource = Resource(
        path="file", targets={"target": Location(path=REMOTE + "/file")}
    )
    resources = {"file": resource}
    if kind == "escape":
        resource.path = "../outside"
    elif kind == "parent_symlink":
        (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
        resource.path = "link/file"
    elif kind == "collision":
        resources["other"] = Resource(
            path="other", targets={"target": Location(path=REMOTE + "/file")}
        )
    elif kind == "unsupported":
        resource.targets = {
            "target": Location(path="s3://bucket/prefix/", entityType="Directory")
        }
    elif kind == "query":
        resource.targets = {"target": Location(path=REMOTE + "/file?download=1")}
    else:
        with (tmp_path / "file").open("wb") as stream:
            stream.truncate(250000001)
    path = descriptor(tmp_path, resources=resources)
    monkeypatch.setattr(
        "fileroute.clients.sharepoint.SharePointClient.open",
        lambda profile=None, **kw: pytest.fail("authenticated"),
    )
    with pytest.raises(ValueError):
        plan_push(path, root=tmp_path)


def test_push_dry_run_and_reference_targets(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    (tmp_path / "out/guide #1.docx").write_text("doc")
    child = tmp_path / "child.yaml"
    save(
        Catalog(
            path="out",
            targets={"target": Location(path=REMOTE)},
            resources={"entry0": Resource(path="guide #1.docx")},
        ),
        child,
    )
    path = tmp_path / "root.yaml"
    path.write_text("catalogs:\n  entry0:\n    descriptor: child.yaml\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "fileroute.clients.sharepoint.SharePointClient.open",
        lambda profile=None, **kw: pytest.fail("authenticated"),
    )
    result = CliRunner().invoke(app, ["push", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "guide%20%231.docx" in result.output


def test_pull_sources_not_targets_and_dispatch(tmp_path, monkeypatch):
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="download/file.csv",
                sources={"source": Location(uri="s3://bucket/source.csv")},
                targets={"target": Location(path=REMOTE + "/file")},
            )
        },
    )
    calls = []
    item = SimpleNamespace(
        is_directory=False, download=lambda target: calls.append(target)
    )
    client = SimpleNamespace(
        get_item=lambda location: calls.append(location.path) or item,
        close=lambda: None,
    )
    monkeypatch.setattr(
        "fileroute.clients.s3.S3Client.open", lambda profile=None, **kw: client
    )
    entries = plan_pull(path, root=tmp_path)
    pull(entries)
    assert calls == ["s3://bucket/source.csv", tmp_path / "download/file.csv"]


def test_pull_refuses_multiple_sources(tmp_path):
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="output",
                sources={
                    "primary": Location(uri="s3://bucket/one"),
                    "secondary": Location(uri="s3://bucket/two"),
                },
            )
        },
    )
    with pytest.raises(ValueError, match="exactly one source"):
        plan_pull(path, root=tmp_path)


def test_pull_dry_run_no_auth(tmp_path, monkeypatch):
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="file", sources={"source": Location(uri="s3://bucket/file")}
            )
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "fileroute.clients.s3.S3Client.open",
        lambda profile=None, **kw: pytest.fail("authenticated"),
    )
    result = CliRunner().invoke(app, ["pull", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output


def test_selected_pull_skips_invalid_sibling_and_dispatches_only_selection(
    tmp_path, monkeypatch
):
    path = descriptor(
        tmp_path,
        resources={
            "good": Resource(
                path="good.csv",
                sources={"source": Location(uri="s3://bucket/good.csv")},
            ),
            "bad": Resource(
                path="bad.csv", sources={"source": Location(path="not-a-remote-source")}
            ),
        },
    )
    assert [
        entry.remote for entry in plan_pull(path, root=tmp_path, selector="good")
    ] == ["s3://bucket/good.csv"]
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["pull", str(path), "--select", "good", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "good.csv" in result.output and "bad.csv" not in result.output
    calls = []
    item = SimpleNamespace(
        is_directory=False, download=lambda target: calls.append(target)
    )
    monkeypatch.setattr(
        "fileroute.clients.s3.S3Client.open",
        lambda profile=None, **kw: SimpleNamespace(
            get_item=lambda location: calls.append(location.path) or item,
            close=lambda: None,
        ),
    )
    result = CliRunner().invoke(app, ["pull", str(path), "--select", "good"])
    assert result.exit_code == 0, result.output
    assert calls == ["s3://bucket/good.csv", tmp_path / "good.csv"]


def test_selected_push_inherits_targets_and_skips_unsupported_sibling(
    tmp_path, monkeypatch
):
    (tmp_path / "out/sub").mkdir(parents=True)
    (tmp_path / "out/sub/good.csv").write_text("good")
    (tmp_path / "out/bad.csv").write_text("bad")
    path = descriptor(
        tmp_path,
        path="out",
        targets={"target": Location(path=REMOTE)},
        catalogs={
            "batch": Catalog(resources={"good": Resource(path="sub/good.csv")}),
            "other": Catalog(
                resources={
                    "bad": Resource(
                        path="bad.csv",
                        targets={
                            "target": Location(
                                path="s3://bucket/prefix/", entityType="Directory"
                            )
                        },
                    )
                }
            ),
        },
    )
    selected = plan_push(path, root=tmp_path, selector="batch")
    assert [entry.destination for entry in selected] == [REMOTE + "/sub/good.csv"]
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["push", str(path), "--select", "batch", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "sub/good.csv" in result.output and "bad.csv" not in result.output
    with patch("fileroute.transfer.push", autospec=True, return_value=()) as publish:
        result = CliRunner().invoke(app, ["push", str(path), "--select", "batch"])
    assert result.exit_code == 0, result.output
    publish.assert_called_once_with(selected, profile=None, run_dir=None)
    with pytest.raises(ValueError, match="provider differs"):
        plan_push(path, root=tmp_path, selector="other")


def test_selected_linked_catalog_and_selector_errors(tmp_path):
    (tmp_path / "file.csv").write_text("data")
    linked = tmp_path / "linked.yaml"
    save(
        Catalog(
            resources={
                "file": Resource(
                    path="file.csv",
                    sources={"source": Location(uri="s3://bucket/file.csv")},
                    targets={"target": Location(path=REMOTE + "/file.csv")},
                )
            }
        ),
        linked,
    )
    path = tmp_path / "root.yaml"
    path.write_text("catalogs:\n  linked:\n    descriptor: linked.yaml\n")
    assert len(plan_pull(path, root=tmp_path, selector="linked")) == 1
    assert len(plan_push(path, root=tmp_path, selector="linked")) == 1
    assert len(plan_pull(path, root=tmp_path, selector="linked.file")) == 1
    assert (
        len(plan_push(path, root=tmp_path, selector="/catalogs/linked/resources/file"))
        == 1
    )
    with pytest.raises(ValueError, match="not found"):
        plan_pull(path, root=tmp_path, selector="unknown")
    with pytest.raises(ValueError, match="owning resource or catalog"):
        plan_pull(
            path,
            root=tmp_path,
            selector="/catalogs/linked/resources/file/sources/source",
        )
    with pytest.raises(ValueError, match="owning resource or catalog"):
        plan_push(
            path,
            root=tmp_path,
            selector="/catalogs/linked/resources/file/targets/target",
        )


def test_selected_name_ambiguity_and_empty_scope(tmp_path):
    path = descriptor(
        tmp_path,
        catalogs={
            "first": Catalog(resources={"file": Resource(path="one")}),
            "second": Catalog(resources={"file": Resource(path="two")}),
        },
    )
    with pytest.raises(ValueError, match="ambiguous"):
        plan_pull(path, root=tmp_path, selector="file")
    with pytest.raises(ValueError, match="first.file"):
        plan_pull(path, root=tmp_path, selector="first.file")


def test_directory_pull_validates_all_remote_paths_before_writes(tmp_path, monkeypatch):
    path = descriptor(
        tmp_path,
        catalogs={
            "entry0": Catalog(
                path="downloads", sources={"source": Location(uri="s3://bucket/root/")}
            )
        },
    )
    calls = []
    children = [
        SimpleNamespace(
            path="root/ok.csv", download=lambda target: calls.append(target)
        ),
        SimpleNamespace(
            path="root/../escape.csv", download=lambda target: calls.append(target)
        ),
    ]
    item = SimpleNamespace(
        path="root", is_directory=True, iter_files=lambda: iter(children)
    )
    monkeypatch.setattr(
        "fileroute.clients.s3.S3Client.open",
        lambda profile=None, **kw: SimpleNamespace(
            get_item=lambda location: item, close=lambda: None
        ),
    )
    with pytest.raises(ValueError, match="outside"):
        pull(plan_pull(path, root=tmp_path, recursive=True, selector="entry0"))
    assert calls == []


def test_directional_planning_ignores_opposite_location_errors(tmp_path):
    (tmp_path / "file").write_text("data")
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="file",
                sources={"source": Location(uri="s3://bucket/file")},
                targets={"target": Location(path="not-a-remote-target")},
            )
        },
    )
    assert plan_pull(path, root=tmp_path)[0].remote == "s3://bucket/file"
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="file",
                sources={
                    "source": Location.model_validate({
                        "uri": "s3://bucket/file",
                        "service_type": ServiceType.SHAREPOINT,
                    })
                },
                targets={"target": Location(path=REMOTE + "/file")},
            )
        },
    )
    assert plan_push(path, root=tmp_path)[0].destination == REMOTE + "/file"


def test_planning_before_and_after_resolve_write_is_identical(tmp_path):
    from fileroute.descriptor import load, resolve, save

    (tmp_path / "out").mkdir()
    (tmp_path / "out/guide.docx").write_text("doc")
    path = descriptor(
        tmp_path,
        path="out",
        targets={"target": Location(path=REMOTE)},
        resources={"guide": Resource(path="guide.docx")},
    )
    before = plan_push(path, root=tmp_path)
    save(resolve(load(path)), path)
    assert plan_push(path, root=tmp_path) == before


def test_pull_uses_selected_s3_id_with_a_stale_uri(tmp_path, monkeypatch):
    from fileroute.clients.s3 import S3Client

    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="download.csv",
                sources={
                    "source": Location(
                        uri="s3://bucket/other.csv",
                        serviceId="bucket:file.csv",
                        serviceType=ServiceType.S3,
                        locateBy="serviceId",
                    )
                },
            )
        },
    )
    calls = []
    item = SimpleNamespace(
        is_directory=False, download=lambda target: calls.append(target)
    )
    client = S3Client(client=object())
    monkeypatch.setattr(
        client,
        "get_from_id",
        lambda item_id, *, entity_type: calls.append(item_id) or item,
    )
    monkeypatch.setattr(client, "get_by_url", lambda url: pytest.fail("URL lookup"))
    monkeypatch.setattr(S3Client, "open", lambda profile=None, **kw: client)
    pull(plan_pull(path, root=tmp_path))
    assert calls == ["bucket:file.csv", tmp_path / "download.csv"]


def test_push_uses_saved_sharepoint_folder_id(tmp_path, monkeypatch):
    from fileroute.clients.sharepoint import SharePointClient

    (tmp_path / "file.csv").write_text("data")
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="file.csv",
                targets={
                    "target": Location(
                        uri=REMOTE,
                        serviceType=ServiceType.SHAREPOINT,
                        site="dev",
                        drive="Docs",
                        siteId="site-id",
                        driveId="drive-id",
                        serviceId="folder-id",
                        locateBy="serviceId",
                        entityType="Directory",
                    )
                },
            )
        },
    )
    client = SharePointClient(access_token="fake")
    calls = []
    monkeypatch.setattr(SharePointClient, "open", lambda profile=None, **kw: client)
    monkeypatch.setattr(client, "get_site_id", lambda *args: pytest.fail("site lookup"))
    monkeypatch.setattr(
        client, "get_drive_id", lambda *args, **kw: pytest.fail("drive lookup")
    )
    monkeypatch.setattr(
        client,
        "get_item_metadata",
        lambda drive, **kw: (
            calls.append((drive, kw)) or {"id": "folder-id", "folder": {}}
        ),
    )
    monkeypatch.setattr(
        client,
        "_put_file",
        lambda url, path: (
            calls.append(url) or {"id": "new", "name": "file.csv", "file": {}}
        ),
    )
    push(plan_push(path, root=tmp_path))
    assert calls[0] == ("drive-id", {"item_id": "folder-id"})


def _descriptor(root: Path) -> Path:
    descriptor = root / "config" / "fileroute.yaml"
    descriptor.parent.mkdir()
    descriptor.write_text(
        "profile: fileroute-catalog\ncatalogs:\n  documentation:\n    path: docs/_output\n    targets:\n      target:\n        path: https://contoso.sharepoint.com/sites/dev/Shared%20Documents/Docs\n        serviceType: SharePoint\n"
    )
    return descriptor


def test_plan_nested_and_dry_run_does_not_authenticate(tmp_path, monkeypatch):
    descriptor = _descriptor(tmp_path)
    directory = tmp_path / "docs" / "_output"
    (directory / "surveys").mkdir(parents=True)
    (directory / "index.docx").write_bytes(b"doc")
    (directory / "surveys" / "catalog.xlsx").write_bytes(b"xls")
    files = plan_push(
        descriptor, root=tmp_path, recursive=True, selector="documentation"
    )
    assert [f.relative for f in files] == [
        Path("index.docx"),
        Path("surveys/catalog.xlsx"),
    ]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "fileroute.clients.sharepoint.SharePointClient.open",
        lambda profile=None, **kw: pytest.fail("authenticated on dry run"),
    )
    result = CliRunner().invoke(
        app,
        [
            "push",
            str(descriptor),
            "--dry-run",
            "--recursive",
            "--select",
            "documentation",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "surveys/catalog.xlsx" in result.output


def test_missing_or_symlink_fails_before_transfer(tmp_path):
    descriptor = _descriptor(tmp_path)
    with pytest.raises(ValueError, match="missing"):
        plan_push(descriptor, root=tmp_path, recursive=True, selector="documentation")
    directory = tmp_path / "docs" / "_output"
    directory.mkdir(parents=True)
    (directory / "ok.docx").write_bytes(b"ok")
    (directory / "escape").symlink_to(tmp_path / "docs", target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        plan_push(descriptor, root=tmp_path, recursive=True, selector="documentation")


def test_placeholder_cannot_trigger_authentication(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "fileroute.clients.sharepoint.SharePointClient.open",
        lambda profile=None, **kw: pytest.fail("authenticated"),
    )
    (tmp_path / "a").touch()
    target = Location(path="https://your-tenant.sharepoint.com/sites/YOUR-SITE/Docs")
    doc = Catalog(resources={"a": Resource(path="a", targets={"out": target})})
    with pytest.raises(ValueError, match="placeholder"):
        plan_push(doc, root=tmp_path)


def test_file_resource_uses_root_and_remote_filename(tmp_path, monkeypatch):
    (tmp_path / "local.docx").write_bytes(b"document")
    descriptor = tmp_path / "fileroute.yaml"
    descriptor.write_text(
        "profile: fileroute-catalog\nresources:\n  guide:\n    path: local.docx\n    targets:\n      target:\n        path: \n          https://example.sharepoint.com/sites/dev/Shared%20Documents/Docs/published.docx\n"
    )
    files = plan_push(descriptor, root=tmp_path)
    calls = []
    client = SimpleNamespace(
        _upload=lambda target, local: calls.append((
            target.address.path,
            target.remaining,
            local.read_bytes(),
        )),
        close=lambda: None,
    )
    monkeypatch.setattr(
        "fileroute.clients.sharepoint.SharePointClient.open",
        lambda profile=None, **kw: client,
    )
    push(files)
    assert calls == [
        (
            "https://example.sharepoint.com/sites/dev/Shared%20Documents/Docs/published.docx",
            None,
            b"document",
        )
    ]


def test_google_drive_folder_and_exact_file_targets(tmp_path, monkeypatch):
    (tmp_path / "report.pdf").write_bytes(b"pdf")
    folder = "https://drive.google.com/drive/folders/folder-id?usp=sharing"
    file = "https://drive.google.com/file/d/file-id/view?usp=sharing"
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="report.pdf",
                targets={
                    "primary": Location(path=folder),
                    "secondary": Location(path=file),
                },
            )
        },
    )
    calls = []
    client = SimpleNamespace(
        _bind_upload=lambda loc, rel, boundaries: BoundUpload(loc, rel),
        close=lambda: None,
        _upload=lambda target, local: calls.append((
            target.address.service_id,
            target.remaining,
            local.read_bytes(),
        )),
    )
    monkeypatch.setattr(
        "fileroute.clients.googledrive.GoogleDriveClient.open",
        lambda profile=None, **kw: client,
    )
    planned = plan_push(path, root=tmp_path)
    assert [entry.relative for entry in planned] == [Path("report.pdf"), None]
    assert planned[1].location.service_id == "file-id"
    assert planned[0].destination == f"{folder} :: report.pdf"
    push(planned)
    assert calls == [
        ("folder-id", Path("report.pdf"), b"pdf"),
        ("file-id", None, b"pdf"),
    ]


def test_google_drive_scoped_directory_and_mixed_targets_dry_run(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "report.csv").write_bytes(b"data")
    path = descriptor(
        tmp_path,
        path="out",
        resources={"report": Resource(path="report.csv")},
        targets={
            "primary": Location(
                path="reports",
                serviceType=ServiceType.GOOGLE_DRIVE,
                drive="My Drive",
                entityType="Directory",
            ),
            "secondary": Location(path=REMOTE),
        },
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "fileroute.clients.googledrive.GoogleDriveClient.open",
        lambda profile=None, **kw: pytest.fail("Google authenticated during planning"),
    )
    monkeypatch.setattr(
        "fileroute.clients.sharepoint.SharePointClient.open",
        lambda profile=None, **kw: pytest.fail(
            "SharePoint authenticated during planning"
        ),
    )
    planned = plan_push(path, root=tmp_path)
    assert len(planned) == 2
    assert planned[0].destination == "reports :: report.csv"
    result = CliRunner().invoke(app, ["push", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output


def test_google_drive_exact_file_collision_and_unresolved_path(tmp_path):
    (tmp_path / "one.csv").write_bytes(b"one")
    (tmp_path / "two.csv").write_bytes(b"two")
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="one.csv",
                targets={
                    "target": Location(path="https://drive.google.com/file/d/same/view")
                },
            ),
            "entry1": Resource(
                path="two.csv",
                targets={
                    "target": Location(path="https://drive.google.com/open?id=same")
                },
            ),
        },
    )
    with pytest.raises(ValueError, match="Multiple local files"):
        plan_push(path, root=tmp_path)
    path = descriptor(
        tmp_path,
        resources={
            "entry0": Resource(
                path="one.csv",
                targets={
                    "target": Location(
                        path="reports/one.csv",
                        serviceType=ServiceType.GOOGLE_DRIVE,
                        drive="My Drive",
                    )
                },
            )
        },
    )
    with pytest.raises(ValueError, match="needs an ID"):
        plan_push(path, root=tmp_path)
