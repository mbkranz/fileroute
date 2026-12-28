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
                provider = PROVIDERS[ServiceType.GOOGLE_DRIVE]
                assert isinstance(provider, GoogleForms)
                assert [o["value"] for o in choices] == provider.choices[
                    option["value"]
                ]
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
    targets = load(ROOT / "catalog.yaml").resources["reservations"].targets
    assert targets
    target = targets["google"]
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
        serviceType=ServiceType.GOOGLE_DRIVE,
        entityType="Form",
        drive="Pilot",
        path="Reservations",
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
            Mock(),
            Location(serviceType=ServiceType.GOOGLE_DRIVE, entityType="Form", **values),
        )


def inputs(name):
    schema, targets = form_source(
        load(ROOT / "catalog.yaml"), "reservations", root=ROOT
    )
    t = targets[name]
    assert t.service_type
    return PROVIDERS[t.service_type], schema, t


def transport_for(google, fail=None):
    if not google:
        rest = ListRest()
        rest.fail = fail
        return rest, rest
    session = GoogleSession()
    session.fail = fail
    drive = GoogleDriveClient(
        credentials=Mock(valid=True, token="fixture"),
        session=Mock(request=session.request, close=session.close),
    )
    return drive, session


@pytest.mark.parametrize("name", ["google", "sharepoint"])
def test_real_creation_and_bound_replay(name):
    client, schema, target = inputs(name)
    google = name == "google"
    transport, state = transport_for(google)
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
    assert client.verify(transport, schema, target) == key
    if isinstance(state, GoogleSession):
        assert not state.closed and state.form
        state.form["items"][0]["title"] = "changed"
    else:
        state.ct["ClientFormCustomFormatter"] = "{}"
    with pytest.raises(ValueError):
        client.verify(transport, schema, target)
    assert len(state.writes) == (3 if google else 6)


@pytest.mark.parametrize("fail", ["batch", "move", "layout"])
def test_acknowledgement_lost_after_success(fail):
    google = fail != "layout"
    client, schema, target = inputs("google" if google else "sharepoint")
    transport, state = transport_for(google, fail)
    ids = []
    assert client.create(transport, schema, target, record=ids.append) == ids[0]
    assert len(state.writes) == (3 if google else 6)


@pytest.mark.parametrize("failure", ["create", "missing", "stale"])
def test_google_stops_without_retry(failure):
    client, schema, t = inputs("google")
    drive, state = transport_for(True, failure)
    saved = []
    with pytest.raises(
        GoogleApiError if failure == "stale" else FormCreationUnconfirmed
    ) as caught:
        client.create(drive, schema, t, record=saved.append)
    assert "private" not in str(caught.value)
    assert saved == ([] if failure == "create" else ["draft"])
    assert len(state.writes) == (1 if failure == "create" else 3)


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
    transport, state = transport_for(name == "google")

    def failed(key):
        raise OSError("private")

    with pytest.raises(FormCreationUnconfirmed) as err:
        client.create(transport, schema, t, record=failed)
    assert err.value.service_id == (
        "draft" if isinstance(state, GoogleSession) else state.key
    )
    assert len(state.writes) == 1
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
    assert isinstance(lookup["SchemaXml"], str)
    lookup["SchemaXml"] = lookup["SchemaXml"].replace(rest.library, key)
    with pytest.raises(ValueError, match="lookup"):
        client.verify(rest, schema, t)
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


def test_configured_session_allocates_without_rendering_default_guidance():
    client, schema, target = inputs("sharepoint")
    for row in schema.oneOf:
        if "room" in row.properties:
            row.properties["room"].title = "Guest's room"
    rest = ListRest()
    saved = []
    layout = {"bodyJSONFormatter": {"sections": []}}
    session = client.setup(rest, schema, layout=lambda _: layout)
    with pytest.raises(ValueError, match="quote"):
        client.plan(schema, target)
    assert session.create_list(record=saved.append) == saved[0]
    assert rest.writes == ["list"]
    session.apply(session.plan())
    assert session.plan().previous == layout


def test_offline_planning_only_needs_plan():
    class Preview:
        def plan(self, schema, target):
            return {"title": schema.title}

    plans = plan_forms(
        load(ROOT / "catalog.yaml"),
        "reservations",
        root=ROOT,
        providers={key: Preview() for key in PROVIDERS},
    )
    assert plans == {
        name: {"title": "Reservations"} for name in ("google", "sharepoint")
    }


def test_uncertain_effects_share_a_recovery_boundary():
    from fileroute.clients.googledrive import DriveEffectUnconfirmed
    from fileroute.clients.sharepointrest import SharePointUnconfirmed
    from fileroute.exceptions import (
        SharePointWriteUnconfirmed,
        WorksheetWriteUnconfirmed,
        WriteUnconfirmed,
    )

    for effect in (
        FormCreationUnconfirmed,
        SharePointWriteUnconfirmed,
        WorksheetWriteUnconfirmed,
        DriveEffectUnconfirmed,
        SharePointUnconfirmed,
    ):
        assert issubclass(effect, WriteUnconfirmed)


def test_publish_once_and_read_verified_responses():
    provider, schema, target = inputs("google")
    drive, state = transport_for(True)
    assert isinstance(provider, GoogleForms) and isinstance(state, GoogleSession)
    target.service_id = provider.create(drive, schema, target, record=Mock())
    target.locate_by = "serviceId"
    with pytest.raises(ValueError):
        provider.responses(drive, schema, target)
    state.fail = "publish"
    for _ in range(2):
        assert provider.publish(drive, schema, target) == "draft"
    assert len(state.writes) == 4
    one, two = {"responseId": "one"}, {"responseId": "two"}
    state.pages = {
        None: {"responses": [one], "nextPageToken": "next"},
        "next": {"responses": [one, two]},
    }
    assert provider.responses(drive, schema, target) == [one, two]
    assert provider.responses(drive, schema, target, response_id="one") == [one]
    state.pages.update({"next": {"nextPageToken": "next"}})
    with pytest.raises(ValueError, match="pagination"):
        provider.responses(drive, schema, target)
    state.pages[None]["responses"] = [two]
    with pytest.raises(ValueError, match="identity"):
        provider.responses(drive, schema, target, response_id="one")
    assert state.form
    state.form["settings"] = {}
    with pytest.raises(ValueError, match="settings"):
        provider.responses(drive, schema, target)


@pytest.fixture
def unversioned_form():
    from examples.forms.check_playwright import Page
    from fileroute.clients.sharepointrest import SharePointRest, SharePointTarget

    provider, schema, _ = inputs("sharepoint")
    page = Page()
    page.db.fail = "etag"
    rest = SharePointRest(page, SharePointTarget(**vars(page.db.target)))
    session = provider.setup(rest, schema)
    session.create_list(record=lambda key: None)
    return session, page.db


@pytest.mark.parametrize("failure", ["etag", "ignored"])
def test_confirmed_form_only_without_version_protection(unversioned_form, failure):
    from fileroute.clients.sharepointrest import SharePointConflict

    session, db = unversioned_form
    db.fail = failure
    plan = session.plan()
    assert plan.unversioned == ["item layout", "subject"]
    with pytest.raises(SharePointConflict, match="version protection"):
        session.apply(plan)
    assert db.writes == ["list"]
    session.apply(plan, allow_unversioned=True)
    assert db.writes == ["list", "Title", "operation", "room", "notes", "layout"]
    session.apply(session.plan())
    assert len(db.writes) == 6
    with pytest.raises(SharePointConflict):
        session.client.delete(plan.columns[0].resource, etag=None)
    with pytest.raises(SharePointConflict):
        session.client.merge(plan.columns[0].resource, {}, etag=None)


@pytest.mark.parametrize(
    "failure", ["changed", "missing", "lost", "layout", "downgrade"]
)
def test_unversioned_form_stops_on_drift_or_uncertain_write(unversioned_form, failure):
    from fileroute.clients.sharepointrest import (
        SharePointConflict,
        SharePointUnconfirmed,
    )

    session, db = unversioned_form
    original = db.merge
    if failure == "downgrade":
        db.fail = None
    plan = session.plan()

    def merge(path, payload, *, etag):
        if failure == "missing":
            db.writes.append("Title")
            return
        original(path, payload, etag=etag)
        if failure == "lost":
            raise OSError("lost")
        if failure == "layout":
            db.ct["ClientFormCustomFormatter"] = '{"owner":"another editor"}'
        if failure == "downgrade":
            db.fail = "etag"

    db.merge = merge
    if failure == "changed":
        db.fields[0]["Description"] = "concurrent edit"
    error = (
        SharePointConflict
        if failure in ("changed", "downgrade")
        else SharePointUnconfirmed
    )
    with pytest.raises(error):
        session.apply(plan, allow_unversioned=True)
    assert "layout" not in db.writes
    assert len(db.writes) == {"changed": 1, "lost": 2, "missing": 2}.get(failure, 5)


def test_form_approval_never_retries_a_precondition_failure(
    unversioned_form, monkeypatch
):
    from fileroute.clients.sharepointrest import SharePointConflict

    session, db = unversioned_form
    db.fail = "ignored"
    plan = session.plan()
    page = session.client.page
    evaluate = page.evaluate
    attempts = []

    def reject(script, args):
        if args["headers"].get("X-HTTP-Method") == "MERGE":
            attempts.append(args["headers"].get("IF-MATCH"))
            return 412, "", None
        return evaluate(script, args)

    monkeypatch.setattr(page, "evaluate", reject)
    with pytest.raises(SharePointConflict, match="412"):
        session.apply(plan, allow_unversioned=True)
    assert attempts == ['"1"']
    assert db.writes == ["list"]
