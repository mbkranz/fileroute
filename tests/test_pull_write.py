"""Acquisition observations persist only to successfully pulled source origins."""

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from expectations import expect, required
from jsonschema import Draft202012Validator
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.clients.sharepoint import SharePointClient, SharePointItem
from fileroute.descriptor import load, save
from fileroute.models import Catalog, Location, Resource
from fileroute.transfer import plan_pull, pull

REMOTE = "https://tenant.sharepoint.com/sites/dev/Docs"


@pytest.fixture
def remote(monkeypatch):
    items, content, requests = {}, {}, []
    hook = SimpleNamespace(download=lambda item_id: None)

    def lookup(location):
        key = location.service_id or location.remote_path
        requests.append(key)
        return items[key]

    def download(*, item_id, **kwargs):
        hook.download(item_id)
        value = content[item_id]
        if isinstance(value, Exception):
            raise value
        return value

    client = Mock(spec=SharePointClient, get_item=lookup, download_content=download)

    def add(key, *, item_id=None, directory=False, data=b"downloaded"):
        item_id = item_id or "id-" + key
        name = Path(key).name
        parent = Path(key).parent.as_posix()
        payload = {
            "id": item_id,
            "name": name,
            "webUrl": f"{REMOTE}/{key}",
            "parentReference": {
                "driveId": "drive-a",
                "siteId": "site-a",
                "path": f"/drives/drive-a/root:/{parent if parent != '.' else ''}",
            },
            **({"folder": {}} if directory else {}),
        }
        item = SharePointItem._from_api_response(payload, client, path=key)
        items[key] = items[item_id] = item
        content[item_id] = data
        return item

    monkeypatch.setattr(SharePointClient, "open", lambda profile=None, **kw: client)
    return add, requests, hook


def catalog(tmp_path, *, key="file.csv", directory=False):
    descriptor = tmp_path / "catalog.yaml"
    entity = (
        Catalog(path="download", sources={"source": Location(uri=f"{REMOTE}/{key}")})
        if directory
        else Resource(
            path="download/file.csv",
            sources={"source": Location(uri=f"{REMOTE}/{key}", meta={"keep": True})},
            targets={},
        )
    )
    save(
        Catalog.model_validate({
            **{("catalogs" if directory else "resources"): {"report": entity}}
        }),
        descriptor,
    )
    return descriptor


def test_pull_write_uses_acquisition_metadata_and_reports_completion(
    tmp_path, monkeypatch, remote
):
    add, requests, _ = remote
    add("file.csv")
    descriptor = catalog(tmp_path)
    descriptor.write_text("# retained comment\n" + descriptor.read_text())
    monkeypatch.chdir(tmp_path)
    before = datetime.now(timezone.utc)
    result = CliRunner().invoke(
        app,
        ["pull", str(descriptor), "--write", "--run-dir", "runs", "--format", "json"],
    )
    after = datetime.now(timezone.utc)
    assert result.exit_code == 0, result.output
    (receipt,) = json.loads(result.stdout)
    source = required(load(descriptor).resources["report"].sources)["source"]
    assert requests == ["file.csv"]  # No second metadata-only resolution.
    assert source.source_locator() == ("uri", REMOTE + "/file.csv")
    assert source.service_id == "id-file.csv"
    assert source.drive_id == "drive-a" and source.site_id == "site-a"
    assert source.path == "file.csv" and source.meta == {"keep": True}
    assert source.last_pull_date_time
    assert before <= source.last_pull_date_time <= after
    assert source.last_pull_date_time is not None
    assert receipt["completed_at"] == source.last_pull_date_time.isoformat().replace(
        "+00:00", "Z"
    )
    assert receipt["outcome"] == "complete" and receipt["metadata_written"]
    assert receipt["metadata_error"] is None
    assert json.loads(Path(receipt["report"]).read_text()) == receipt
    assert descriptor.read_text().startswith("# retained comment")
    assert load(descriptor).resources["report"].targets == {}
    assert (tmp_path / "download/file.csv").read_bytes() == b"downloaded"


def test_write_updates_only_selected_physical_origin(tmp_path, remote):
    add, _, _ = remote
    add("file.csv")
    child = catalog(tmp_path)
    untouched = tmp_path / "untouched.yaml"
    save(Catalog(resources={"other": Resource(path="other.csv")}), untouched)
    root = tmp_path / "root.yaml"
    root.write_text(
        "catalogs:\n  linked:\n    descriptor: catalog.yaml\n"
        "  untouched:\n    descriptor: untouched.yaml\n"
    )
    root_before, untouched_before = root.read_bytes(), untouched.read_bytes()
    expanded = load(root, resolve_references=True)
    plan = plan_pull(expanded, root=tmp_path, selector="linked.report")
    assert plan == plan_pull(root, root=tmp_path, selector="linked.report")
    pull(plan, write=True)
    assert (
        required(load(child).resources["report"].sources)["source"].service_id
        == "id-file.csv"
    )
    assert root.read_bytes() == root_before
    assert untouched.read_bytes() == untouched_before


@pytest.mark.parametrize("dry_run", [False, True])
def test_plain_pull_and_write_dry_run_never_edit_descriptors(
    tmp_path, monkeypatch, remote, dry_run
):
    add, requests, _ = remote
    add("file.csv")
    descriptor = catalog(tmp_path)
    before = descriptor.read_bytes()
    monkeypatch.chdir(tmp_path)
    options = ["--write", "--dry-run"] if dry_run else []
    result = CliRunner().invoke(app, ["pull", str(descriptor), *options])
    assert result.exit_code == 0, result.output
    assert descriptor.read_bytes() == before
    assert requests == ([] if dry_run else ["file.csv"])
    assert (tmp_path / "download/file.csv").exists() is not dry_run


def test_write_failure_preserves_acquisition_and_does_not_stop_other_downloads(
    tmp_path, monkeypatch, remote
):
    add, requests, _ = remote
    add("file.csv")
    add("other.csv")
    descriptor = catalog(tmp_path)
    document = load(descriptor)
    document.resources["other"] = Resource(
        path="download/other.csv",
        sources={"source": Location(uri=REMOTE + "/other.csv")},
    )
    save(document, descriptor)
    before = descriptor.read_bytes()
    monkeypatch.chdir(tmp_path)

    def refuse_save(*args):
        raise OSError("read-only descriptor")

    monkeypatch.setattr("fileroute.transfer.save", refuse_save)
    result = CliRunner().invoke(
        app,
        ["pull", str(descriptor), "--write", "--format", "json", "--run-dir", "runs"],
    )
    assert result.exit_code == 1
    receipts = json.loads(result.stdout)
    assert requests == ["file.csv", "other.csv"]
    assert all(row["outcome"] == "complete" for row in receipts)
    assert all(not row["metadata_written"] for row in receipts)
    assert all("read-only descriptor" in row["metadata_error"] for row in receipts)
    assert all(json.loads(Path(row["report"]).read_text()) == row for row in receipts)
    assert (
        "Downloaded" in result.stderr
        and "could not save source metadata" in result.stderr
    )
    assert descriptor.read_bytes() == before
    assert (tmp_path / "download/file.csv").read_bytes() == b"downloaded"
    assert (tmp_path / "download/other.csv").read_bytes() == b"downloaded"


def test_later_failed_acquisition_keeps_preceding_source_write(tmp_path, remote):
    add, _, _ = remote
    add("file.csv")
    add("other.csv", data=OSError("download failed"))
    descriptor = catalog(tmp_path)
    document = load(descriptor)
    document.resources["other"] = Resource(
        path="download/other.csv",
        sources={"source": Location(uri=REMOTE + "/other.csv")},
    )
    save(document, descriptor)
    with pytest.raises(OSError, match="download failed"):
        pull(
            plan_pull(descriptor, root=tmp_path), write=True, run_dir=tmp_path / "runs"
        )
    restored = load(descriptor)
    assert (
        required(restored.resources["report"].sources)["source"].last_pull_date_time
        is not None
    )
    assert (
        required(restored.resources["other"].sources)["source"].last_pull_date_time
        is None
    )
    reports = sorted((tmp_path / "runs").glob("**/receipt.json"))
    assert [json.loads(path.read_text())["outcome"] for path in reports] == [
        "complete",
        "failed",
    ]


def test_changed_source_version_never_updates_pull_time(tmp_path, remote):
    add, requests, hook = remote
    item = add("file.csv")
    item._api_payload["eTag"] = "version-1"
    descriptor = catalog(tmp_path)
    document = load(descriptor)
    required(document.resources["report"].sources)[
        "source"
    ].last_pull_date_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    save(document, descriptor)
    before = descriptor.read_bytes()
    output = tmp_path / "download/file.csv"
    output.parent.mkdir()
    output.write_bytes(b"previous")

    def change_version(item_id):
        item._api_payload["eTag"] = "version-2"

    hook.download = change_version
    with pytest.raises(ValueError, match="Source changed during download"):
        pull(
            plan_pull(descriptor, root=tmp_path), write=True, run_dir=tmp_path / "runs"
        )
    assert requests == ["file.csv", "file.csv"]  # Only the normal version check.
    assert descriptor.read_bytes() == before and output.read_bytes() == b"previous"
    report = json.loads(next((tmp_path / "runs").glob("**/receipt.json")).read_text())
    assert report["outcome"] == "failed" and report["completed_at"] is None
    assert not report["metadata_written"]


@pytest.mark.parametrize("failure", [False, True])
def test_directory_metadata_is_saved_only_after_every_file_succeeds(
    tmp_path, monkeypatch, remote, failure
):
    add, _, hook = remote
    folder = add("folder", directory=True)
    first = add("folder/a.csv")
    last = add(
        "folder/b.csv", data=OSError("second file failed") if failure else b"last"
    )
    monkeypatch.setattr(folder, "iter_files", lambda: iter([first, last]))
    descriptor = catalog(tmp_path, key="folder", directory=True)
    before = descriptor.read_bytes()

    def check_unstamped(item_id):
        assert descriptor.read_bytes() == before

    hook.download = check_unstamped
    if failure:
        with pytest.raises(OSError, match="second file failed"):
            pull(
                plan_pull(descriptor, root=tmp_path, recursive=True, selector="report"),
                write=True,
            )
        assert descriptor.read_bytes() == before
    else:
        receipts = pull(
            plan_pull(descriptor, root=tmp_path, recursive=True, selector="report"),
            write=True,
        )
        source = required(expect(load(descriptor).catalogs["report"], Catalog).sources)[
            "source"
        ]
        assert source.service_id == folder.id  # Never save a child's identity here.
        assert source.last_pull_date_time is not None
        assert source.last_pull_date_time.isoformat().replace("+00:00", "Z") == (
            receipts[-1].completed_at
        )
        assert all(receipt.metadata_written for receipt in receipts)
    assert (tmp_path / "download/a.csv").read_bytes() == b"downloaded"


@pytest.mark.parametrize("root_catalog", [False, True])
def test_empty_directory_acquisition_can_record_completion(
    tmp_path, monkeypatch, remote, root_catalog
):
    add, _, _ = remote
    folder = add("folder", directory=True)
    monkeypatch.setattr(folder, "iter_files", lambda: iter(()))
    descriptor = catalog(tmp_path, key="folder", directory=True)
    if root_catalog:
        nested = load(descriptor).catalogs["report"]
        save(expect(nested, Catalog), descriptor)
    (receipt,) = pull(
        plan_pull(
            descriptor,
            root=tmp_path,
            recursive=True,
            selector="$" if root_catalog else "report",
        ),
        write=True,
    )
    assert receipt.output.is_dir() and receipt.outcome == "complete"
    assert receipt.metadata_written and receipt.completed_at is not None
    restored = load(descriptor)
    owner = restored if root_catalog else expect(restored.catalogs["report"], Catalog)
    source = required(owner.sources)["source"]
    assert source.service_id == folder.id


@pytest.mark.parametrize("removed", [False, True])
def test_changed_binding_is_not_overwritten_after_download(tmp_path, remote, removed):
    add, _, hook = remote
    add("file.csv")
    descriptor = catalog(tmp_path)

    def change_binding(item_id):
        document = load(descriptor)
        resource = document.resources["report"]
        if removed:
            resource.sources = None
        else:
            assert resource.sources
            resource.sources["source"].uri = REMOTE + "/replacement.csv"
        save(document, descriptor)

    hook.download = change_binding
    (receipt,) = pull(plan_pull(descriptor, root=tmp_path), write=True)
    assert receipt.outcome == "complete" and not receipt.metadata_written
    assert (tmp_path / "download/file.csv").read_bytes() == b"downloaded"
    assert receipt.metadata_error
    sources = load(descriptor).resources["report"].sources
    if removed:
        assert "no longer exists" in receipt.metadata_error and sources is None
        return
    assert "binding changed" in receipt.metadata_error and sources
    source = sources["source"]
    assert source.uri == REMOTE + "/replacement.csv"
    assert source.last_pull_date_time is None


def test_write_preflight_protects_root_descriptor_and_requires_origins(
    tmp_path, remote
):
    _, requests, _ = remote
    child = catalog(tmp_path)
    document = load(child)
    document.resources["report"].path = "root.yaml"
    save(document, child)
    root = tmp_path / "root.yaml"
    root.write_text("catalogs:\n  linked:\n    descriptor: catalog.yaml\n")
    before = root.read_bytes(), child.read_bytes()
    with pytest.raises(ValueError, match="overlaps a descriptor"):
        plan_pull(load(root, resolve_references=True), root=tmp_path)
    assert (root.read_bytes(), child.read_bytes()) == before
    with pytest.raises(ValueError, match="created by plan_pull"):
        memory = Catalog(resources={"report": document.resources["report"]})
        pull(plan_pull(memory, root=tmp_path), write=True)
    assert requests == []


def test_pull_datetime_validates_and_serializes_as_a_source_property():
    source = Location.model_validate({
        "uri": REMOTE + "/file.csv",
        "lastPullDateTime": "2026-12-09T12:30:00-06:00",
    })
    document = Catalog(
        resources={"report": Resource(path="file.csv", sources={"source": source})}
    )
    payload = document.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert payload["resources"]["report"]["sources"]["source"]["lastPullDateTime"] == (
        "2026-12-09T18:30:00Z"
    )
    Draft202012Validator(Catalog.model_json_schema(by_alias=True)).validate(payload)
    for invalid in ["2026-12-09T12:30:00", 42, "invalid"]:
        with pytest.raises(ValueError):
            Location(uri=REMOTE + "/file.csv", lastPullDateTime=invalid)
    with pytest.raises(ValueError, match="only on sources"):
        Catalog(
            targets={
                "target": Location(
                    path=REMOTE, lastPullDateTime=source.last_pull_date_time
                )
            }
        )
