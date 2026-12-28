import pytest
from expectations import required

from fileroute.descriptor import resolve
from fileroute.models import Catalog, Location, Resource, ServiceType


@pytest.mark.parametrize(
    "alias", ["GoogleDrive", "google_drive", "google-drive", "google", "gdrive"]
)
def test_service_alias_is_enum(alias):
    location = Location.model_validate({
        "path": "https://drive.google.com/file/d/123",
        "service_type": alias,
    })
    assert location.service_type is ServiceType.GOOGLE_DRIVE
    assert (
        location.model_dump(mode="json", by_alias=True, exclude_unset=True)[
            "serviceType"
        ]
        == "GoogleDrive"
    )


def test_resolution_preserves_clickable_urls_and_local_provenance():
    url = "https://tenant.sharepoint.com/sites/dev/Shared%20Documents/Guide.docx"
    original = Catalog(
        resources={
            "entry0": Resource(
                path="out.docx",
                sources={"source": Location(path="guide.qmd")},
                targets={"target": Location(path=url)},
            )
        }
    )
    result = resolve(original)
    resolved = result.resources["entry0"]
    target = required(resolved.targets)["target"]
    assert required(original.resources["entry0"].targets)["target"].service_type is None
    assert target.service_type is ServiceType.SHAREPOINT
    assert target.uri == url
    assert required(resolved.sources)["source"].service_type is None
    assert resolve(result) == result


@pytest.mark.parametrize("office_type", ["w", "x", "p"])
def test_sharepoint_office_links_resolve_sources_and_targets(office_type):
    from fileroute.resolution import source_address

    url = (
        f"https://tenant.sharepoint.com/:{office_type}:/r/sites/dev/"
        "Shared%20Documents/Notes/Storyboarding%20%26%20Planning.docx"
        "?d=wexample&csf=1&web=1&e=example#section"
    )
    source = Location(
        uri=url,
        meta={"webUrl": url},
        path="Notes/Storyboarding & Planning.docx",
        serviceType=ServiceType.SHAREPOINT,
        locateBy="uri",
        site="dev",
        drive="Shared Documents",
    )
    original = Catalog(
        sources={"source": source}, targets={"target": Location(path=url)}
    )
    result = resolve(original)
    assert result.sources is not None
    address = source_address(result.sources["source"])
    assert address is not None
    for location in (address, source_address(required(result.targets)["target"])):
        assert location is not None
        assert (location.site, location.drive, location.remote_path) == (
            "dev",
            "Shared Documents",
            "Notes/Storyboarding & Planning.docx",
        )
        assert location is not None
        assert location.path == url
    assert result.sources is not None
    assert (
        result.sources["source"].uri == result.sources["source"].meta["webUrl"] == url
    )
    assert result.sources is not None
    assert result.sources["source"].path == source.path
    assert resolve(result) == result
    assert original.targets is not None
    assert original.targets["target"].service_type is None


@pytest.mark.parametrize(
    "path", ["/:w:/s/dev/opaque", "/:w:/r/unparsed", "/:w:/r/sites"]
)
def test_sharepoint_opaque_or_incomplete_office_links_remain_unsupported(path):
    with pytest.raises(ValueError, match="Cannot parse SharePoint site"):
        resolve(
            Catalog(
                sources={"source": Location(uri="https://tenant.sharepoint.com" + path)}
            )
        )


def test_sharepoint_office_source_lookup_uses_decoded_path(monkeypatch):
    from fileroute.clients.sharepoint import SharePointClient

    url = (
        "https://tenant.sharepoint.com/:w:/r/sites/dev/"
        "Shared%20Documents/Notes/Storyboarding%20%26%20Planning.docx?web=1"
    )
    client = SharePointClient(access_token="fake", host_url="other.sharepoint.com")
    calls = []

    def site_id(site):
        calls.append((client.host_url, site))
        return "site-id"

    def drive_id(site, *, drive_name):
        calls.append((site, drive_name))
        return "drive-id"

    def metadata(drive, *, item_path):
        calls.append((drive, item_path))
        return {
            "id": "item-id",
            "name": "Storyboarding & Planning.docx",
            "file": {},
            "parentReference": {"driveId": drive},
        }

    monkeypatch.setattr(client, "get_site_id", site_id)
    monkeypatch.setattr(client, "get_drive_id", drive_id)
    monkeypatch.setattr(client, "get_item_metadata", metadata)
    item = client.get_item(
        Location(
            uri=url,
            path="local.docx",
            locateBy="uri",
            serviceType=ServiceType.SHAREPOINT,
        )
    )
    assert item.id == "item-id"
    assert calls == [
        ("tenant.sharepoint.com", "dev"),
        ("site-id", "Shared Documents"),
        ("drive-id", "Notes/Storyboarding & Planning.docx"),
    ]
    assert client.host_url == "other.sharepoint.com"


@pytest.mark.parametrize(
    "url",
    [
        "https://sharepoint.com.evil.example/file",
        "https://notsharepoint.com/file",
        "https://s3.evil.example/bucket/file",
        "https://example.com/link",
        "relative/file",
    ],
)
def test_unknown_targets_require_explicit_provider(url):
    with pytest.raises(ValueError, match="Cannot resolve target"):
        resolve(Catalog(targets={"target": Location(path=url)}))


def test_unknown_source_can_be_provenance():
    result = resolve(
        Catalog(sources={"source": Location(uri="https://example.org/article")})
    )
    assert result.sources is not None
    assert result.sources["source"].service_type is None


def test_conflicting_provider_fails():
    with pytest.raises(ValueError, match="conflicts"):
        resolve(
            Catalog(
                targets={
                    "target": Location.model_validate({
                        "path": "s3://bucket/file",
                        "service_type": ServiceType.SHAREPOINT,
                    })
                }
            )
        )


def test_explicit_provider_allows_nonstandard_remote_locator():
    result = resolve(
        Catalog(
            targets={
                "target": Location.model_validate({
                    "path": "https://example.org/file",
                    "service_type": ServiceType.SHAREPOINT,
                })
            }
        )
    )
    assert result.targets is not None
    assert result.targets["target"].service_type is ServiceType.SHAREPOINT


def test_resolve_cli_preview_write_and_idempotence(tmp_path, monkeypatch):
    import json

    import yaml_support as yaml
    from typer.testing import CliRunner

    from fileroute.cli import app

    path = tmp_path / "catalog.yaml"
    url = "https://tenant.sharepoint.com/sites/dev/Docs/guide%20one.docx"
    path.write_text(
        yaml.safe_dump({
            "resources": {
                "guide": {
                    "path": "out.docx",
                    "sources": {"source": {"path": "guide.qmd"}},
                    "targets": {"target": {"path": url}},
                }
            }
        })
    )
    before = path.read_bytes()
    monkeypatch.setattr(
        "fileroute.descriptor.client_class_for",
        lambda _: pytest.fail("provider lookup"),
    )
    runner = CliRunner()
    preview = runner.invoke(app, ["resolve", str(path)])
    assert preview.exit_code == 0, preview.output
    target = json.loads(preview.output)["resources"]["guide"]["targets"]["target"]
    assert target == {
        "uri": url,
        "locateBy": "uri",
        "serviceType": "SharePoint",
        "site": "dev",
        "drive": "Docs",
        "path": "guide one.docx",
    }
    assert path.read_bytes() == before
    written = runner.invoke(app, ["resolve", str(path), "--write"])
    assert written.exit_code == 0, written.output
    first = path.read_bytes()
    assert runner.invoke(app, ["resolve", str(path), "--write"]).exit_code == 0
    assert path.read_bytes() == first
    assert yaml.safe_load(first)["resources"]["guide"]["sources"] == {
        "source": {"path": "guide.qmd"}
    }


def test_resolve_preserves_references_and_does_not_edit_referenced_files(tmp_path):
    from typer.testing import CliRunner

    from fileroute.cli import app
    from fileroute.descriptor import load
    from fileroute.models import CatalogLink

    child = tmp_path / "child.yaml"
    child.write_text(
        "resources:\n  entry0:\n    path: file\n    sources:\n      source:\n        uri: s3://bucket/file\n"
    )
    before = child.read_bytes()
    parent = tmp_path / "parent.yaml"
    parent.write_text("catalogs:\n  entry0:\n    descriptor: child.yaml\n")
    result = CliRunner().invoke(app, ["resolve", str(parent), "--write"])
    assert result.exit_code == 0, result.output
    assert isinstance(list(load(parent).catalogs.values())[0], CatalogLink)
    assert child.read_bytes() == before


def test_failed_resolve_write_leaves_descriptor_unchanged(tmp_path):
    from typer.testing import CliRunner

    from fileroute.cli import app

    path = tmp_path / "catalog.yaml"
    path.write_text(
        "targets:\n target:\n   path: s3://bucket/file\n   serviceType: SharePoint\n"
    )
    before = path.read_bytes()
    result = CliRunner().invoke(app, ["resolve", str(path), "--write"])
    assert result.exit_code == 1
    assert "conflicts" in result.output
    assert path.read_bytes() == before


def test_offline_provider_paths_and_url_ids():
    doc = resolve(
        Catalog(
            targets={
                "primary": Location(
                    path="Reports/a.docx",
                    serviceType=ServiceType.SHAREPOINT,
                    site="Facilities",
                    drive="Shared Documents",
                ),
                "secondary": Location(
                    path="Reports/a.docx",
                    serviceType=ServiceType.GOOGLE_DRIVE,
                    drive="Facilities Shared Drive",
                ),
                "archive": Location(
                    path="reports/a.csv",
                    serviceType=ServiceType.S3,
                    bucket="data-bucket",
                ),
                "additional": Location(
                    path="https://drive.google.com/file/d/abc_DEF-123/view"
                ),
                "alternate": Location(path="s3://data-bucket/reports/a.csv"),
            }
        )
    )
    assert doc.targets is not None
    sp, google, s3, google_url, s3_url = doc.targets.values()
    assert (sp.site, sp.drive, sp.path) == (
        "Facilities",
        "Shared Documents",
        "Reports/a.docx",
    )
    assert (google.drive, google.path) == ("Facilities Shared Drive", "Reports/a.docx")
    assert (s3.bucket, s3.path) == ("data-bucket", "reports/a.csv")
    assert google_url.service_id == "abc_DEF-123"
    assert (s3_url.bucket, s3_url.path) == ("data-bucket", "reports/a.csv")
    assert resolve(doc) == doc


def test_provider_neutral_resolved_location_round_trip():
    from fileroute.resolution import ResolvedLocation

    loc = Location(
        path="Reports/a.docx",
        serviceType=ServiceType.SHAREPOINT,
        site="Facilities",
        drive="Docs",
        remotePath="Reports/a.docx",
    )
    resolved = ResolvedLocation.from_location(loc)
    assert resolved.context == {"site": "Facilities", "drive": "Docs"}
    assert resolved.remote_path == "Reports/a.docx"
    resolved.apply(loc)
    assert loc.service_type is ServiceType.SHAREPOINT


@pytest.mark.parametrize(
    "location,match",
    [
        (
            Location(
                path="Reports/a.docx",
                serviceType=ServiceType.SHAREPOINT,
                site="Facilities",
            ),
            "drive",
        ),
        (
            Location(path="Reports/a.docx", serviceType=ServiceType.GOOGLE_DRIVE),
            "drive",
        ),
        (Location(path="reports/a.csv", serviceType=ServiceType.S3), "bucket"),
        (Location(path="s3://bucket/a.csv", bucket="another"), "conflicts"),
        (
            Location(
                path="https://tenant.sharepoint.com/sites/Facilities/Docs/file",
                site="Other",
            ),
            "conflicts",
        ),
    ],
)
def test_under_scoped_or_conflicting_metadata(location, match):
    with pytest.raises(ValueError, match=match):
        resolve(Catalog(targets={"target": location}))


def test_online_sharepoint_populates_site_drive_item_ids(monkeypatch):
    from fileroute.clients.sharepoint import SharePointClient

    client = SharePointClient(access_token="fake")
    calls = []
    monkeypatch.setattr(
        client, "get_site_id", lambda name: calls.append(("site", name)) or "site-id"
    )
    monkeypatch.setattr(
        client,
        "get_drive_id",
        lambda site_id, drive_name: calls.append(("drive", drive_name)) or "drive-id",
    )
    monkeypatch.setattr(
        client,
        "get_item_metadata",
        lambda drive_id, *, item_path: {
            "id": "item-id",
            "name": "a.docx",
            "file": {},
            "parentReference": {"driveId": drive_id},
        },
    )
    monkeypatch.setattr(SharePointClient, "open", lambda profile=None, **kw: client)
    location = Location(
        path="Reports/a.docx",
        serviceType=ServiceType.SHAREPOINT,
        site="Facilities",
        drive="Docs",
    )
    result = required(
        resolve(Catalog(targets={"target": location}), online=True).targets
    )["target"]
    assert (result.site_id, result.drive_id, result.service_id, result.entity_type) == (
        None,
        None,
        "item-id",
        "File",
    )
    assert calls == [("site", "Facilities"), ("drive", "Docs")]
    assert location.service_id is None


def test_sharepoint_site_url_uses_default_drive_online(monkeypatch):
    from fileroute.clients.sharepoint import SharePointClient

    client = SharePointClient(access_token="fake")
    monkeypatch.setattr(client, "get_site_id", lambda _: "site-id")
    monkeypatch.setattr(client, "get_drive_id", lambda site_id: "default-drive")
    monkeypatch.setattr(
        client,
        "get_item_metadata",
        lambda drive_id, *, item_path: {
            "id": "root",
            "folder": {},
            "parentReference": {"driveId": drive_id},
        },
    )
    result = required(
        resolve(
            Catalog(
                targets={
                    "target": Location(
                        path="https://tenant.sharepoint.com/sites/Facilities"
                    )
                }
            )
        ).targets
    )["target"]
    assert (result.site, result.drive) == ("Facilities", None)
    online = client.resolve_location(result)
    assert (
        online.context["site_id"],
        online.context["drive_id"],
        online.service_id,
    ) == ("site-id", "default-drive", "root")


def test_sharepoint_source_observations_keep_drive_and_uri_scopes_separate(monkeypatch):
    from fileroute.clients.sharepoint import SharePointClient

    client = SharePointClient(access_token="token", host_url="home.sharepoint.com")
    hosts, requests = [], []
    uri = "https://other.sharepoint.com/sites/data/Docs/old.csv"

    def site_id(site):
        hosts.append((client.host_url, site))
        return (
            "other-site" if client.host_url == "other.sharepoint.com" else "home-site"
        )

    def drive_id(site, *, drive_name):
        assert drive_name == "Docs"
        return site + "-drive"

    def metadata(drive, *, item_path=None, item_id=None):
        requests.append((drive, item_path, item_id))
        return {
            "id": "same-item-id",
            "name": "current.csv",
            "parentReference": {
                "driveId": drive,
                "path": f"/drives/{drive}/root:/New%20place",
            },
        }

    monkeypatch.setattr(SharePointClient, "open", lambda profile=None, **kw: client)
    monkeypatch.setattr(client, "get_site_id", site_id)
    monkeypatch.setattr(client, "get_drive_id", drive_id)
    monkeypatch.setattr(client, "get_item_metadata", metadata)
    catalog = Catalog(
        sources={
            "primary": Location(uri=uri, site="stale", driveId="stale-drive"),
            "secondary": Location(
                path="reports/current.csv",
                serviceType=ServiceType.SHAREPOINT,
                site="data",
                drive="Docs",
            ),
            "archive": Location(
                serviceId="same-item-id",
                serviceType=ServiceType.SHAREPOINT,
                driveId="second-drive",
            ),
            "additional": Location(
                serviceId="same-item-id",
                serviceType=ServiceType.SHAREPOINT,
                siteId="home-site",
                drive="Docs",
            ),
        }
    )
    url_bound, path_bound, by_drive, by_site = required(
        resolve(catalog, online=True).sources
    ).values()
    assert hosts == [("other.sharepoint.com", "data"), ("home.sharepoint.com", "data")]
    assert requests == [
        ("other-site-drive", "old.csv", None),
        ("home-site-drive", "reports/current.csv", None),
        ("second-drive", None, "same-item-id"),
        ("home-site-drive", None, "same-item-id"),
    ]
    assert url_bound.source_locator() == ("uri", uri)
    assert (
        url_bound.path == "New place/current.csv"
        and url_bound.drive_id == "other-site-drive"
    )
    assert url_bound.site is None
    assert path_bound.path == "reports/current.csv" and path_bound.drive_id is None
    assert by_drive.path == by_site.path == "New place/current.csv"
    assert by_drive.drive_id == "second-drive" and by_site.site_id == "home-site"


def test_online_google_named_drive_and_id_url(monkeypatch):
    from fileroute.clients.googledrive import GoogleDriveClient

    calls = []

    def lookup(self, location):
        calls.append((location.drive, location.remote_path, location.service_id))
        return type(
            "Item",
            (),
            {
                "id": "abc" if location.service_id else "file-id",
                "is_directory": False,
                "_drive_id": "drive-id",
            },
        )()

    monkeypatch.setattr(GoogleDriveClient, "get_item", lookup)
    # Exercise provider behavior with a client instance that needs no credentials.
    client = object.__new__(GoogleDriveClient)
    result = GoogleDriveClient.resolve_location(
        client,
        required(
            resolve(
                Catalog(
                    targets={
                        "target": Location(
                            path="Reports/a.docx",
                            serviceType=ServiceType.GOOGLE_DRIVE,
                            drive="Facilities",
                        )
                    }
                )
            ).targets
        )["target"],
    )
    assert result.context["drive_id"] == "drive-id"
    assert result.service_id == "file-id"
    url = required(
        resolve(
            Catalog(
                targets={
                    "target": Location(path="https://drive.google.com/file/d/abc/view")
                }
            )
        ).targets
    )["target"]
    GoogleDriveClient.resolve_location(client, url)
    assert calls == [("Facilities", "Reports/a.docx", None), (None, None, "abc")]


def test_online_s3_verifies_prefix_and_bucket():
    from fileroute.clients.s3 import S3Client

    calls = []
    api = type(
        "Api",
        (),
        {
            "list_objects_v2": lambda self, **kw: (
                calls.append(("list", kw["Prefix"])) or {"KeyCount": 1}
            ),
            "head_bucket": lambda self, **kw: calls.append(("head", kw["Bucket"])),
        },
    )()
    client = S3Client(client=api)
    for path in ("s3://bucket/root/", "s3://bucket"):
        loc = required(
            resolve(Catalog(targets={"target": Location(path=path)})).targets
        )["target"]
        result = client.resolve_location(loc)
        assert result.entity_type == "Directory"
        assert result.service_id is not None
        assert result.service_id.startswith("bucket:")
    assert calls == [("list", "root/"), ("head", "bucket")]


def test_online_cli_write_preserves_url_and_enriches_ids(tmp_path, monkeypatch):
    import yaml_support as yaml
    from typer.testing import CliRunner

    from fileroute.cli import app
    from fileroute.clients.sharepoint import SharePointClient

    path = tmp_path / "catalog.yaml"
    url = "https://tenant.sharepoint.com/sites/Facilities/Docs/Reports/a.docx"
    path.write_text(f"targets:\n  target:\n    path: {url}\n")
    client = SharePointClient(access_token="fake")
    monkeypatch.setattr(SharePointClient, "open", lambda profile=None, **kw: client)
    monkeypatch.setattr(client, "get_site_id", lambda _: "site-id")
    monkeypatch.setattr(client, "get_drive_id", lambda *args, **kw: "drive-id")
    monkeypatch.setattr(
        client,
        "get_item_metadata",
        lambda *args, **kw: {
            "id": "item-id",
            "file": {},
            "name": "a.docx",
            "parentReference": {"driveId": "drive-id"},
        },
    )
    runner = CliRunner()
    result = runner.invoke(app, ["resolve", str(path), "--online", "--write"])
    assert result.exit_code == 0, result.output
    target = yaml.safe_load(path.read_text())["targets"]["target"]
    assert target["uri"] == url
    assert (
        target["siteId"],
        target["driveId"],
        target["serviceId"],
        target["entityType"],
    ) == ("site-id", "drive-id", "item-id", "File")
    first = path.read_bytes()
    assert (
        runner.invoke(app, ["resolve", str(path), "--online", "--write"]).exit_code == 0
    )
    assert path.read_bytes() == first
