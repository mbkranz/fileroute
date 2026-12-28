"""Inferred DOCX/Markdown transfers retain acquisition/publication evidence."""

import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

from fileroute.clients._publication import BoundUpload
from fileroute.descriptor import save
from fileroute.models import Catalog, Location, Resource, ServiceType
from fileroute.transfer import PullEntry, plan_push, pull, push


def client(monkeypatch, *, item=None, uploads=None):
    uploads = uploads if uploads is not None else []
    value = SimpleNamespace(
        get_by_url=lambda url: item,
        get_item=lambda location: item,
        _upload=lambda target, local: uploads.append((
            target.address,
            target.remaining,
            local,
            local.read_bytes(),
        )),
        _bind_upload=lambda address, relative, boundaries: BoundUpload(
            address, relative
        ),
        close=lambda: None,
    )
    monkeypatch.setattr(
        "fileroute.clients.base.BaseClient.open", lambda *a, **kw: value
    )
    return value


def source(data: bytes = b"original DOCX bytes", *, mime_type=None, name="source.docx"):
    return SimpleNamespace(
        id="source-id",
        version="remote-version",
        name=name,
        source_url="https://drive.google.com/file/d/source-id/view",
        mime_type=mime_type,
        is_directory=False,
        download=lambda target: target.write_bytes(data),
    )


@pytest.mark.parametrize("name", ["Brief.doc", "Brief.md", "Brief", "Brief.docx"])
def test_google_native_document_uses_actual_export_extension(tmp_path, name):
    from fileroute.transfer import _source_name

    entry = PullEntry(tmp_path / "brief.md", "remote", ServiceType.GOOGLE_DRIVE)
    actual = _source_name(
        source(mime_type="application/vnd.google-apps.document", name=name), entry
    )
    assert actual.endswith(".docx")
    assert not actual.endswith(".docx.docx")


def test_google_slides_uses_provider_default_pdf_export(tmp_path):
    from fileroute.transfer import _source_name

    entry = PullEntry(tmp_path / "slides.md", "remote", ServiceType.GOOGLE_DRIVE)
    assert _source_name(
        source(
            mime_type="application/vnd.google-apps.presentation", name="Slides.pptx"
        ),
        entry,
    ).endswith(".pdf")


def catalog(tmp_path, document):
    path = tmp_path / "config/catalog.yaml"
    path.parent.mkdir(exist_ok=True)
    save(document, path)
    return path


def receipts(directory):
    return [json.loads(path.read_text()) for path in directory.glob("**/receipt.json")]


def test_explicit_run_directory_retains_plain_download_and_workspace_export_extension(
    tmp_path, monkeypatch
):
    client(
        monkeypatch,
        item=source(mime_type="application/vnd.google-apps.document", name="Brief"),
    )
    entry = PullEntry(
        tmp_path / "document.docx",
        "https://drive.google.com/file/d/source-id/view",
        ServiceType.GOOGLE_DRIVE,
        root=tmp_path,
    )
    (receipt,) = pull((entry,), run_dir=tmp_path / "runs")
    assert receipt.raw_source is not None
    assert receipt.raw_source.name == "Brief.docx"
    assert receipt.raw_source is not None
    assert receipt.raw_source.read_bytes() == receipt.output.read_bytes()


def test_lost_upload_response_records_unknown_and_preserves_completed_publication(
    tmp_path, monkeypatch
):
    (tmp_path / "brief.csv").write_text("reviewed")
    descriptor = catalog(
        tmp_path,
        Catalog(
            resources={
                "brief": Resource(
                    path="brief.csv",
                    targets={
                        "primary": Location(path="s3://bucket/one.csv"),
                        "secondary": Location(path="s3://bucket/two.csv"),
                    },
                )
            }
        ),
    )
    calls = []
    value = client(monkeypatch)

    def upload(target, local):
        calls.append(target.address.path)
        if len(calls) == 2:
            raise TimeoutError("response lost")

    value._upload = upload
    with pytest.raises(TimeoutError, match="response lost"):
        push(plan_push(descriptor, root=tmp_path), run_dir=tmp_path / "runs")
    reports = sorted(receipts(tmp_path / "runs"), key=lambda row: row["destination"])
    assert calls == ["s3://bucket/one.csv", "s3://bucket/two.csv"]
    assert [report["outcome"] for report in reports] == ["complete", "unknown"]
    assert reports[1]["stage"] == "upload" and reports[1]["error"] == "response lost"


@pytest.mark.parametrize("retain_run", [False, True])
def test_push_uses_the_hashed_snapshot_for_each_upload(
    tmp_path, monkeypatch, retain_run
):
    content = {"first": b"one", "second": b"reviewed"}
    resources = {}
    for name, data in content.items():
        (tmp_path / name).write_bytes(data)
        resources[name] = Resource(
            path=name, targets={"archive": Location(path=f"s3://bucket/{name}")}
        )
    plan = plan_push(catalog(tmp_path, Catalog(resources=resources)), root=tmp_path)
    uploaded = []

    def upload(target, local):
        if not uploaded:
            (tmp_path / "second").write_bytes(b"edited during first upload")
        uploaded.append(local.read_bytes())

    client(monkeypatch)._upload = upload
    result = push(plan, run_dir=tmp_path / "runs" if retain_run else None)
    assert uploaded == list(content.values())
    for receipt, (name, data) in zip(result, content.items(), strict=True):
        assert receipt.input == tmp_path / name
        assert receipt.input_sha256 == receipt.output_sha256 == sha256(data).hexdigest()
        assert receipt.outcome == "complete"
        if retain_run:
            assert receipt.output.read_bytes() == data
        else:
            assert not receipt.output.exists()


def test_batch_preparation_failure_precedes_every_upload(tmp_path, monkeypatch):
    resources = {}
    for name in ("first", "second"):
        (tmp_path / name).write_bytes(b"input")
        resources[name] = Resource(
            path=name, targets={"archive": Location(path=f"s3://bucket/{name}")}
        )
    plan = plan_push(catalog(tmp_path, Catalog(resources=resources)), root=tmp_path)
    (tmp_path / "second").unlink()
    uploads = []
    client(monkeypatch, uploads=uploads)
    with pytest.raises(FileNotFoundError):
        push(plan, run_dir=tmp_path / "runs")
    assert uploads == []
    by_resource = {row["resource"]: row for row in receipts(tmp_path / "runs")}
    assert by_resource["first"]["outcome"] == "prepared"
    assert by_resource["second"]["outcome"] == "failed"
    assert by_resource["second"]["stage"] == "prepare"


def test_directory_child_never_borrows_parent_source_identity(tmp_path, monkeypatch):
    child = SimpleNamespace(
        name="child.docx",
        path="root/child.docx",
        is_directory=False,
        download=lambda target: target.write_bytes(b"child bytes"),
    )
    item = SimpleNamespace(
        is_directory=True, path="root", iter_files=lambda: iter([child])
    )
    client(monkeypatch, item=item)
    entry = PullEntry(
        tmp_path / "input",
        "s3://bucket/root",
        ServiceType.S3,
        directory=True,
        root=tmp_path,
        location=Location(
            uri="s3://bucket/root/", serviceId="bucket:root/", locateBy="uri"
        ),
    )
    (receipt,) = pull((entry,), run_dir=tmp_path / "runs")
    assert receipt.source_id is None
    assert receipt.source_version is None
    assert receipt.output.read_bytes() == b"child bytes"
