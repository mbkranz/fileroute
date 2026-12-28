"""Public command handoffs between discovery inventory and byte transfer plans."""

import pytest
from expectations import required
from typer.testing import CliRunner

from fileroute.cli import app
from fileroute.descriptor import load, save
from fileroute.discovery import (
    DiscoveryScan,
    ReconcileDiscoveryRequest,
    reconcile_discovery,
)
from fileroute.models import Catalog, Location, Resource, ServiceType
from fileroute.transfer import plan_pull


@pytest.mark.parametrize("existing", [False, True])
def test_discovery_output_cannot_alias_acquired_artifact(
    tmp_path, monkeypatch, existing
):
    monkeypatch.chdir(tmp_path)
    descriptor = tmp_path / "catalog.yaml"
    document = Catalog(
        path="data",
        targets={},
        sources={
            "source": Location(
                uri="https://drive.google.com/drive/folders/folder",
                resourcePathTemplate="{filename}",
            )
        },
    )
    save(document, descriptor)
    generated = document.model_copy(deep=True)
    generated.resources["brief"] = Resource(
        path="brief.md",
        sources={"source": Location(uri="https://drive.google.com/file/d/file/view")},
    )
    output = tmp_path / "data/brief.md"
    if existing:
        output.parent.mkdir()
        output.write_text("definition: existing authored text\n")
    before = output.read_bytes() if existing else None
    monkeypatch.setattr(
        "fileroute.discovery._collect_discovery", lambda *args, **kwargs: generated
    )

    result = CliRunner().invoke(
        app, ["discover", str(descriptor), "--output", str(output)]
    )

    assert result.exit_code == 1 and "overlaps a pull destination" in result.stderr
    assert output.read_bytes() == before if existing else not output.exists()


def test_written_discovery_inventory_is_pullable_without_conversion(tmp_path):
    descriptor = tmp_path / "catalog.yaml"
    source = Location(
        uri="https://drive.google.com/drive/folders/existing-folder",
        resourcePathTemplate="{filename}",
    )
    catalog = Catalog(path="acquired", targets={}, sources={"source": source})
    discovered = Resource(
        path="brief.docx",
        sources={
            "source": Location.model_validate({
                "uri": "https://drive.google.com/file/d/existing-file/view",
                "serviceType": ServiceType.GOOGLE_DRIVE,
                "serviceId": "existing-file",
                "locateBy": "serviceId",
                "discovery": {
                    "scope": "",
                    "relativePath": "brief.docx",
                    "name": "brief.docx",
                    "version": "1",
                },
            })
        },
    )
    report = reconcile_discovery(
        ReconcileDiscoveryRequest(
            catalog=catalog,
            scans=[DiscoveryScan(scope="", resources={"brief": discovered})],
            descriptor=descriptor,
            root=tmp_path,
        )
    )
    save(Catalog.model_validate(report.catalog.model_dump(by_alias=True)), descriptor)
    entries = plan_pull(descriptor, root=tmp_path)
    assert len(entries) == 1
    assert entries[0].local == tmp_path / "acquired/brief.docx"
    assert set(load(descriptor).resources) == {"brief"}
    assert (
        required(load(descriptor).sources)["source"].resource_path_template
        == "{filename}"
    )


def test_incomplete_discovery_cli_reports_observations_without_writing(
    tmp_path, monkeypatch
):
    from fileroute.discovery import DiscoveryObservation, DiscoveryResult

    descriptor = tmp_path / "catalog.yaml"
    save(
        Catalog(
            path="data",
            targets={},
            sources={
                "source": Location(
                    uri="https://drive.google.com/drive/folders/existing-folder",
                    resourcePathTemplate="{filename}",
                )
            },
        ),
        descriptor,
    )
    before = descriptor.read_bytes()
    monkeypatch.setattr(
        "fileroute.discovery.discover_report",
        lambda *args, **kwargs: DiscoveryResult(
            catalog=load(descriptor),
            complete=False,
            errors=["listing interrupted"],
            observations=[
                DiscoveryObservation(resource="brief", scope="", statuses=["unknown"])
            ],
        ),
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app, ["discover", str(descriptor), "--write", "--format", "json"]
    )
    assert result.exit_code == 1
    assert '"unknown"' in result.stdout
    assert "listing interrupted" in result.stderr
    assert descriptor.read_bytes() == before
