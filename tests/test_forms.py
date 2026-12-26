"""Offline tests of catalog, generated operations and native form behavior."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from jsonschema import validate

from examples.forms.fixtures import (
    GoogleSession,
    ListRest,
    google_items,
    sharepoint_fields,
)
from examples.forms.generate import PROVIDERS, ROOT, generate
from fileroute.clients.googledrive import (
    FOLDER_MIME,
    GDriveApiDrive,
    GDriveApiFile,
    GoogleDriveClient,
)
from fileroute.clients.googleforms import GoogleForms
from fileroute.descriptor import load, resolve
from fileroute.diagram import build_graph
from fileroute.exceptions import GoogleApiError
from fileroute.forms import FormCreationUnconfirmed, form_source, plan_forms
from fileroute.models import Location, ServiceType
from fileroute.transfer import plan_push


def test_form_catalog_is_not_a_file_transfer():
    catalog = load(ROOT / "catalog.yaml")
    validate(
        catalog.model_dump(mode="json", by_alias=True, exclude_unset=True),
        json.loads(
            (ROOT.parents[1] / "schemas/fileroute-catalog.schema.json").read_text()
        ),
    )
    assert (
        resolve(catalog).resources["reservations"].targets
        == catalog.resources["reservations"].targets
    )
    assert len([n for n in build_graph(catalog).nodes if n.entity_type == "Form"]) == 2
    with pytest.raises(ValueError, match="plan_forms"):
        plan_push(catalog, root=ROOT)
    with pytest.raises(ValueError, match="offline"):
        resolve(catalog, online=True)


def test_google_section_paths_and_identity():
    plan = generate()["google"]
    assert plan["create"] == {
        "params": {"unpublished": True},
        "body": {"info": {"title": "Reservations", "documentTitle": "Room Bookings"}},
    }
    batch = plan["batchUpdate"]
    assert (
        batch["requests"][0]["updateSettings"]["settings"]["emailCollectionType"]
        == "VERIFIED"
    )
    assert batch["writeControl"]["requiredRevisionId"] == "{revisionId}"
    items = google_items(batch)
    chooser = items[0]["questionItem"]["question"]
    bindings = plan["questionFields"]
    assert chooser["required"] and bindings[chooser["questionId"]] == (
        None,
        "operation",
    )
    schema = json.loads((ROOT / "reservation.schema.json").read_text())
    options = chooser["choiceQuestion"]["options"]
    assert len(options) == len(schema["oneOf"]) == 4
    for option, variant in zip(options, schema["oneOf"], strict=True):
        start = next(
            i
            for i, item in enumerate(items)
            if item["itemId"] == option["goToSectionId"]
        )
        assert (
            items[start]["title"]
            == option["value"]
            == variant["properties"]["operation"]["const"]
        )
        fields = {}
        for item in items[start + 1 :]:
            assert "pageBreakItem" not in item, "Would fall through to another branch"
            q = item["questionItem"]["question"]
            section, name = bindings[q["questionId"]]
            assert section == option["value"]
            fields[name] = q["required"]
            if name == "room":
                choices = q["choiceQuestion"]["options"]
                assert all(o["goToAction"] == "SUBMIT_FORM" for o in choices)
                assert [o["value"] for o in choices] == PROVIDERS[
                    ServiceType.GOOGLE_DRIVE
                ].choices[option["value"]]
                break
        assert fields == {
            k: k in variant["required"]
            for k in variant["properties"]
            if k != "operation"
        }


def test_sharepoint_native_fields_and_layout():
    plan = generate()["sharepoint"]
    assert plan["create"]["BaseTemplate"] == 100
    assert plan["mergeTitle"]["MaxLength"] == 120 and not plan["mergeTitle"]["Required"]
    fields = {field.get("Name"): field for field in sharepoint_fields(plan)}
    assert {
        name: (field.get("Type"), field.get("Required"))
        for name, field in fields.items()
    } == {
        "operation": ("Choice", "TRUE"),
        "room": ("Lookup", "FALSE"),
        "notes": ("Note", "TRUE"),
    }
    assert fields["room"].get("List") == "{aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa}"
    layout = json.loads(plan["mergeContentType"]["ClientFormCustomFormatter"])
    assert {s["fields"][0] for s in layout["bodyJSONFormatter"]["sections"]} == {
        *fields,
        "subject",
    }
    guidance = layout["footerJSONFormatter"]["txtContent"]
    assert all(
        o.text in guidance for o in fields["operation"].findall("./CHOICES/CHOICE")
    )
    assert "Subject optional." in guidance and "Room leave blank." in guidance


def test_missing_choices_fail_before_rendering_an_unusable_form():
    google = ServiceType.GOOGLE_DRIVE
    providers = {**PROVIDERS, google: replace(PROVIDERS[google], choices={})}
    with pytest.raises(ValueError, match="choices"):
        plan_forms(
            load(ROOT / "catalog.yaml"), "reservations", root=ROOT, providers=providers
        )


def test_invalid_discriminator_fails_closed(tmp_path):
    schema = json.loads((ROOT / "reservation.schema.json").read_text())
    schema["oneOf"].append(schema["oneOf"][0])
    (tmp_path / "reservation.schema.json").write_text(json.dumps(schema))
    with pytest.raises(ValueError, match="distinct discriminator"):
        plan_forms(
            load(ROOT / "catalog.yaml"),
            "reservations",
            root=tmp_path,
            providers=PROVIDERS,
        )


def test_drive_parent_and_form_binding():
    target = load(ROOT / "catalog.yaml").resources["reservations"].targets["google"]
    assert generate()["google"]["destination"] == {
        "driveId": "synthetic-drive",
        "path": "Facilities/Room Bookings",
    }
    drive = GoogleDriveClient(credentials=Mock())
    folder = GDriveApiFile(
        id="parent",
        name="Facilities",
        mimeType=FOLDER_MIME,
        parents=["synthetic-drive"],
    )
    form = GDriveApiFile(
        id="abc",
        name="Room Bookings",
        mimeType="application/vnd.google-apps.form",
        parents=["parent"],
    )

    def check(matches):
        drive.list_children = Mock(side_effect=[[folder], matches])
        result = GoogleForms.check_destination(drive, target)
        drive.list_children.assert_called_with(
            "parent", drive_id="synthetic-drive", name="Room Bookings"
        )
        return result

    assert check([]) == "parent"
    with pytest.raises(ValueError, match="Occupied"):
        check([form])
    target.service_id = "abc"
    target.locate_by = "serviceId"
    assert check([form]) == "parent"
    with pytest.raises(ValueError, match="missing"):
        check([])
    with pytest.raises(ValueError, match="mismatched"):
        check([form.model_copy(update={"id": "other"})])
    with pytest.raises(ValueError, match="mismatched"):
        check([form.model_copy(update={"mimeType": "text/plain"})])
    with pytest.raises(ValueError, match="ambiguous"):
        check([form, form.model_copy(update={"id": "other"})])
    drive.list_children = Mock(return_value=[])
    with pytest.raises(FileNotFoundError):
        GoogleForms.check_destination(drive, target)


def test_named_drive_must_be_unique_and_folder_id_can_scope_directly():
    drive = GoogleDriveClient(credentials=Mock())
    target = Location(
        serviceType="GoogleDrive", entityType="Form", drive="Pilot", path="Reservations"
    )
    drive.list_drives = Mock(
        return_value=[
            GDriveApiDrive(id="first", name="Pilot"),
            GDriveApiDrive(id="second", name="Pilot"),
        ]
    )
    with pytest.raises(ValueError, match="ambiguous"):
        GoogleForms.check_destination(drive, target)
    drive.list_drives.return_value = drive.list_drives.return_value[:1]
    drive.list_children = Mock(return_value=[])
    assert GoogleForms.check_destination(drive, target) == "first"
    drive.get_file = Mock(
        return_value=GDriveApiFile(id="folder", name="Forms", mimeType=FOLDER_MIME)
    )
    target.drive = None
    target.root_id = "folder"
    assert GoogleForms.check_destination(drive, target) == "folder"


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"path": "Intake"},
        {"driveId": "D"},
        {"drive": "Pilot", "driveId": "D", "path": "X"},
        {"rootId": "F", "path": "../outside"},
        {"drive": "Pilot", "path": "Name/"},
    ],
)
def test_incomplete_or_conflicting_destination(values):
    with pytest.raises(ValueError):
        GoogleForms.check_destination(
            Mock(), Location(serviceType="GoogleDrive", entityType="Form", **values)
        )


def inputs(name):
    schema, targets = form_source(
        load(ROOT / "catalog.yaml"), "reservations", root=ROOT
    )
    t = targets[name]
    return PROVIDERS[t.service_type], schema, t


def drive_session(fail=None):
    session = GoogleSession()
    session.fail = fail
    return GoogleDriveClient(
        credentials=Mock(valid=True, token="fixture"), session=session
    )


@pytest.mark.parametrize("name", ["google", "sharepoint"])
def test_real_creation_and_bound_replay(name):
    client, schema, target = inputs(name)
    google = name == "google"
    transport = drive_session() if google else ListRest()
    state = transport.session if google else transport
    saved = []

    def record(key):
        assert len(state.writes) == 1
        saved.append(key)

    key = client.create(transport, schema, target, record=record)
    assert saved == [key]
    with pytest.raises(ValueError):
        client.create(transport, schema, target, record=record)
    target.locate_by = "serviceId" if google else "uri"
    target.service_id = key
    assert client.create(transport, schema, target, record=record) == key
    if google:
        assert not state.closed
        state.form["items"][0]["title"] = "changed"
    else:
        state.ct["ClientFormCustomFormatter"] = "{}"
    with pytest.raises(ValueError):
        client.create(transport, schema, target, record=record)
    assert len(state.writes) == (3 if google else 6)


@pytest.mark.parametrize("fail", ["batch", "move", "layout"])
def test_acknowledgement_lost_after_success(fail):
    google = fail != "layout"
    client, schema, target = inputs("google" if google else "sharepoint")
    transport = drive_session(fail) if google else ListRest()
    if not google:
        transport.fail = fail
    ids = []
    assert client.create(transport, schema, target, record=ids.append) == ids[0]
    assert len(transport.session.writes if google else transport.writes) == (
        3 if google else 6
    )


@pytest.mark.parametrize("failure", ["create", "missing", "stale"])
def test_google_stops_without_retry(failure):
    client, schema, t = inputs("google")
    drive = drive_session(failure)
    saved = []
    with pytest.raises(
        GoogleApiError if failure == "stale" else FormCreationUnconfirmed
    ) as caught:
        client.create(drive, schema, t, record=saved.append)
    assert "private" not in str(caught.value)
    assert saved == ([] if failure == "create" else ["draft"])
    assert len(drive.session.writes) == (1 if failure == "create" else 3)


@pytest.mark.parametrize("failure", ["etag", "field", "library", "origin"])
def test_sharepoint_guards(failure):
    client, schema, t = inputs("sharepoint")
    rest = ListRest()
    rest.fail = failure
    if failure == "library":
        rest.library = "other"
    if failure == "origin":
        rest.target.origin = "https://other.sharepoint.com"
    saved = []
    with pytest.raises(FormCreationUnconfirmed if failure == "field" else ValueError):
        client.create(rest, schema, t, record=saved.append)
    assert (
        len(rest.writes) == {"etag": 1, "field": 3, "library": 0, "origin": 0}[failure]
    )


@pytest.mark.parametrize("name", ["google", "sharepoint"])
def test_checkpoint_failure_preserves_id_and_stops(name):
    client, schema, t = inputs(name)
    transport = drive_session() if name == "google" else ListRest()

    def failed(key):
        raise OSError("private")

    with pytest.raises(FormCreationUnconfirmed) as err:
        client.create(transport, schema, t, record=failed)
    assert err.value.service_id == ("draft" if name == "google" else transport.key)
    assert len(transport.session.writes if name == "google" else transport.writes) == 1
    assert "private" not in str(err.value)


def test_sharepoint_precondition_conflict_stops_before_adding_fields():
    client, schema, t = inputs("sharepoint")
    rest = ListRest()
    rest.merge = Mock(side_effect=ValueError("HTTP 412"))
    saved = []
    with pytest.raises(ValueError, match="412"):
        client.create(rest, schema, t, record=saved.append)
    assert saved == [rest.key] and rest.writes == ["list"]
    rest.merge.assert_called_once()


def test_bound_list_rejects_lookup_drift():
    client, schema, t = inputs("sharepoint")
    rest = ListRest()
    key = client.create(rest, schema, t, record=lambda _: None)
    t.locate_by = "uri"
    t.service_id = key
    lookup = next(f for f in rest.fields if f["InternalName"] == "room")
    lookup["SchemaXml"] = lookup["SchemaXml"].replace(rest.library, key)
    with pytest.raises(ValueError, match="lookup"):
        client.create(rest, schema, t, record=lambda _: None)
    assert len(rest.writes) == 6


def test_interactive_session_checks_site_and_closes(monkeypatch):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from fileroute.clients.sharepointrest import (
        SharePointConflict,
        SharePointTarget,
        sign_in,
    )

    url = "https://example.sharepoint.com/sites/A"
    with pytest.raises(ValueError):
        SharePointTarget.from_urls(url + "/Lists/Bookings", url + "2/Rooms")
    target = SharePointTarget.from_urls(url + "/Lists/Bookings", url + "/Rooms/Floor")
    pw = Mock()
    browser = pw.chromium.launch.return_value
    page = browser.new_context.return_value.new_page.return_value
    page.evaluate.side_effect = [url + "/", url + "2/"]
    module = SimpleNamespace(
        Error=RuntimeError, sync_playwright=lambda: nullcontext(pw)
    )
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)
    wait = Mock()
    with sign_in(target, "chromium", wait_for_user=wait) as tab:
        assert tab is page
        wait.assert_called_once()
    with (
        pytest.raises(SharePointConflict),
        sign_in(target, "chrome", wait_for_user=wait),
    ):
        pytest.fail("A different site must be rejected")
    assert browser.close.call_count == 2


def test_playwright_rest_creation_and_read_only_replay():
    from examples.forms.check_playwright import check

    check()
