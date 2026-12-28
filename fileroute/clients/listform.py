"""Plan, conditionally apply and verify SharePoint list fields and default form layouts."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from uuid import UUID
from xml.etree import ElementTree as ET

from fileroute.exceptions import GraphApiError
from fileroute.forms import FormCreationUnconfirmed, _checkpoint
from .sharepointrest import (
    SharePointConflict,
    SharePointRejected,
    SharePointRest,
    SharePointUnconfirmed,
    is_computed_title_alias,
)


@dataclass(frozen=True)
class Column:
    name: str
    kind: str
    help: str = ""
    required: bool = False
    choices: tuple[str, ...] = ()
    max_length: int | None = None
    builtin_title: bool = False
    hidden_input: bool = False
    minimum: int | None = None
    decimals: int | None = None
    indexed: bool = False
    default: str | None = None

    def creation_body(self, library: str) -> dict:
        """Use identical XML and field options for preview and creation."""
        return {
            "parameters": {
                "__metadata": {"type": "SP.XmlSchemaFieldCreationInformation"},
                "Options": 1 | 8 | 32,
                "SchemaXml": field_xml(self, library),
            }
        }


def field_xml(column: Column, library: str) -> str:
    attrs = dict(
        Name=column.name,
        StaticName=column.name,
        DisplayName=column.name,
        Type=column.kind,
        Description=column.help,
        Required=str(column.required).upper(),
    )
    if column.hidden_input:
        attrs.update(ShowInNewForm="FALSE", ShowInEditForm="FALSE")
    if column.kind == "Lookup":
        attrs.update(List="{" + library + "}", ShowField="Title", Mult="FALSE")
    elif column.kind == "Note":
        attrs.update(RichText="FALSE", AppendOnly="FALSE", NumLines="6")
    elif column.kind == "Number":
        if column.minimum is not None:
            attrs["Min"] = str(column.minimum)
        if column.decimals is not None:
            attrs["Decimals"] = str(column.decimals)
    elif column.choices:
        attrs.update(Format="Dropdown", FillInChoice="FALSE")
    if column.max_length:
        attrs["MaxLength"] = str(column.max_length)
    if column.indexed:
        attrs["Indexed"] = "TRUE"
    field = ET.Element("Field", attrs)
    if column.choices:
        options = ET.SubElement(field, "CHOICES")
        for name in column.choices:
            ET.SubElement(options, "CHOICE").text = name
    if column.default is not None:
        ET.SubElement(field, "Default").text = column.default
    return ET.tostring(field, encoding="unicode")


def _guid(value):
    return str(UUID(value))


@dataclass(frozen=True)
class Change:
    name: str
    method: str
    endpoint: str
    body: dict
    etag: str | None = None

    @property
    def resource(self) -> str:
        return self.endpoint.partition("/setShow")[0]

    def summary(self):
        return {"column": self.name, "action": self.method, "settings": self.body}


def column_changes(
    column: Column, fields: list[dict], library: str, base: str
) -> list[Change]:
    """Accept existing encoded internal names only when the workflow title resolves uniquely."""
    name = column.name
    if column.builtin_title:
        matches = [f for f in fields if f["InternalName"].casefold() == "title"]
        conflicts = [
            f
            for f in fields
            if f["InternalName"].casefold() != "title"
            and (f["Title"] or "").casefold() == name.casefold()
            and not is_computed_title_alias(f)
        ]
        if not matches:
            raise SharePointConflict("The built-in Title field is missing.")
        if len(matches) != 1 or conflicts:
            raise SharePointConflict(
                f"Resolve the incompatible or ambiguous {name} field first."
            )
    else:
        matches = [
            f
            for f in fields
            if name.casefold()
            in ((f["Title"] or "").casefold(), f["InternalName"].casefold())
        ]
        if not matches:
            return [
                Change(
                    name,
                    "create",
                    base + "/fields/createfieldasxml",
                    column.creation_body(library),
                )
            ]
    f = matches[0]
    if (
        len(matches) != 1
        or f["TypeAsString"] != column.kind
        or f["ReadOnlyField"]
        or f["Hidden"]
        or f["Sealed"]
        or (
            column.builtin_title
            and (f["InternalName"] != "Title" or f["Title"] not in ("Title", name))
        )
        or (not column.builtin_title and (f["Title"] != name or f.get("FromBaseType")))
    ):
        raise SharePointConflict(
            f"Resolve the incompatible or ambiguous {name} field first."
        )
    xml = ET.fromstring(f["SchemaXml"])
    endpoint = base + "/fields(guid'" + _guid(f["Id"]) + "')"
    props = {}
    if f["Title"] != name:
        props["Title"] = name
    if f["Required"] != column.required:
        props["Required"] = column.required
    if column.help and f.get("Description") != column.help:
        props["Description"] = column.help
    if column.max_length and int(xml.get("MaxLength", "255")) != column.max_length:
        props["MaxLength"] = column.max_length
    if column.kind == "Lookup":
        if (
            xml.get("List", "").strip("{}").lower() != library
            or xml.get("ShowField") != "Title"
            or xml.get("Mult", "FALSE").upper() == "TRUE"
            or xml.get("FieldRef")
            or f.get("IsDependentLookup")
        ):
            raise SharePointConflict(
                f"Use a single primary {name} lookup to the library Title."
            )
    elif column.kind == "Choice":
        current = tuple(n.text for n in xml.findall("./CHOICES/CHOICE"))
        if (
            not current
            or set(current) - set(column.choices)
            or xml.get("FillInChoice", "FALSE").upper() == "TRUE"
        ):
            raise SharePointConflict(
                f"Check the existing {name} options. No choices were removed."
            )
        if current != column.choices:
            props["Choices"] = {"results": list(column.choices)}
        if column.indexed and not f["Indexed"]:
            props["Indexed"] = True
        if column.default is not None:
            if xml.findtext("Default") != column.default:
                props["DefaultValue"] = column.default
    elif column.kind == "Note" and any(
        xml.get(k, "FALSE").upper() == "TRUE" for k in ("RichText", "AppendOnly")
    ):
        raise SharePointConflict(
            f"Check {name}. Expected plain text without appended changes."
        )
    elif column.kind == "Number" and (
        (column.decimals is not None and xml.get("Decimals") != str(column.decimals))
        or (
            column.minimum is not None
            and float(xml.get("Min", "nan")) != column.minimum
        )
    ):
        raise SharePointConflict(f"Check the minimum and decimal places for {name}.")
    changes = []
    if props:
        changes.append(Change(name, "update", endpoint, props))
    for form in ("New", "Edit"):
        setting = f"ShowIn{form}Form"
        show = not column.hidden_input
        if (xml.get(setting, "TRUE").upper() == "TRUE") != show:
            changes.append(
                Change(
                    name, setting, endpoint + f"/set{setting}({str(show).lower()})", {}
                )
            )
    return changes


@dataclass(frozen=True)
class ListFormPlan:
    list_id: str
    library_id: str
    content_type: str
    columns: list[Change]
    previous: dict
    layout: dict
    # Detect edits between preview and confirmation even if the proposed patch is unchanged.
    baseline: tuple
    layout_etag: str | None
    # Exact metadata for edits that lack confirmed conditional writes.
    _unversioned_settings: dict[str, dict] = field(default_factory=dict, repr=False)

    @property
    def unversioned(self) -> list[str]:
        missing = {c.name for c in self.columns if c.method != "create" and not c.etag}
        if self.layout != self.previous and not self.layout_etag:
            missing.add("item layout")
        return sorted(missing)

    def require_versions(self) -> None:
        if self.unversioned:
            raise SharePointConflict(
                "SharePoint did not confirm version protection for "
                + ", ".join(self.unversioned)
                + ". Cannot safely replace these settings. Check the field and layout versions."
            )

    def summary(self):
        return {
            "list_id": self.list_id,
            "library_id": self.library_id,
            "content_type": self.content_type,
            "columns": [change.summary() for change in self.columns],
            "unversioned": self.unversioned,
            "publish_layout": self.previous != self.layout,
            "replace_existing_layout": bool(self.previous)
            and self.previous != self.layout,
        }


_READ_ERRORS = (GraphApiError, KeyError, ValueError, RuntimeError, ET.ParseError)
FIELD_KEYS = (
    "Id,Title,InternalName,TypeAsString,Hidden,ReadOnlyField,Sealed,"
    "FromBaseType,Required,Indexed,Description,SchemaXml"
)
CT_KEYS = "StringId,Hidden,ReadOnly,Sealed,ClientFormCustomFormatter"


@dataclass(frozen=True)
class ListForm:
    """Bind list reconciliation to one borrowed session and the requested field contract."""

    client: SharePointRest
    columns: tuple[Column, ...]
    choice: str
    layout: Callable[[str], dict]
    lookup_list: UUID | None = None

    def create_list(self, *, record: Callable[[str], None]) -> str:
        """Allocate only the blank list under this session's validated site and record its ID."""
        target = self.client.target
        if not callable(record) or not self.lookup_list:
            raise ValueError(
                "Expected a pinned lookup library and a durable ID recorder"
            )
        if self.client.resolve(target.library_path, 1) != str(self.lookup_list):
            raise SharePointConflict("Unexpected lookup library")
        return self.client.create_list(
            target.list_path, 0, record=lambda key: _checkpoint(record, key)
        )

    def provision(self, *, record: Callable[[str], None]) -> str:
        """Create and verify one new list. Reconcile an ambiguous edit without replay."""
        self.layout(self.choice)
        key = self.create_list(record=record)
        lookup = str(self.lookup_list)
        try:
            edits = self.plan(key, lookup)
            if edits.previous:
                raise SharePointConflict("Unexpected layout on a new list")
            self._apply_verified(edits)
        except SharePointRejected:
            raise
        except RuntimeError:
            try:
                observed = self.plan()
                if (
                    observed.list_id != key
                    or observed.library_id != lookup
                    or observed.columns
                    or observed.previous != observed.layout
                ):
                    raise ValueError
            except _READ_ERRORS:
                raise FormCreationUnconfirmed(key) from None
        return key

    def plan(
        self, list_id: str | None = None, library: str | None = None
    ) -> ListFormPlan:
        list_id = list_id or self.client.resolve(self.client.target.list_path, 0)
        library = library or self.client.resolve(self.client.target.library_path, 1)
        list_id, library = _guid(list_id), _guid(library)
        if self.lookup_list and str(self.lookup_list) != library:
            raise SharePointConflict("The lookup library changed.")
        base = f"/web/lists(guid'{list_id}')"
        fields = self.client.collection(base + "/fields?$select=" + FIELD_KEYS)
        columns = self.columns
        changes = []
        snapshots = {}
        by_endpoint = {
            base + f"/fields(guid'{_guid(field['Id'])}')": field for field in fields
        }
        for column in sorted(columns, key=lambda c: not c.builtin_title):
            edits = column_changes(column, fields, library, base)
            if edits and edits[0].method != "create":
                resource = edits[0].resource
                tag = self.client.checked_version(
                    by_endpoint[resource], resource, FIELD_KEYS
                )
                if not tag:
                    snapshots[resource] = by_endpoint[resource]
                edits = [replace(edit, etag=tag) for edit in edits]
            changes.extend(edits)
        types = [
            ct
            for ct in self.client.collection(base + "/contenttypes?$select=" + CT_KEYS)
            if not ct["Hidden"] and not ct["StringId"].lower().startswith("0x0120")
        ]
        if (
            len(types) != 1
            or types[0]["ReadOnly"]
            or types[0]["Sealed"]
            or not re.fullmatch("0x01[0-9a-fA-F]*", types[0]["StringId"])
        ):
            raise SharePointConflict(
                "Select a list with one editable item content type."
            )
        ct = types[0]
        links = self.client.collection(
            base
            + f"/contenttypes('{ct['StringId']}')/fieldlinks?$select=Name,Hidden,Required"
        )
        visible = {link["Name"]: link for link in links if not link["Hidden"]}
        for column in columns:
            if column.hidden_input or any(c.name == column.name for c in changes):
                continue
            internal = next(
                f["InternalName"]
                for f in fields
                if f["Title"] == column.name and f["TypeAsString"] == column.kind
            )
            if (
                internal not in visible
                or visible[internal]["Required"] != column.required
            ):
                raise SharePointConflict(
                    f"Check {column.name} visibility and requirement on the item content type."
                )
        current = json.loads(ct["ClientFormCustomFormatter"] or "{}")
        if not isinstance(current, dict) or not isinstance(
            current.get("bodyJSONFormatter") or {}, dict
        ):
            raise SharePointConflict("Check the existing form formatter.")
        choice = next(
            (f["InternalName"] for f in fields if f["Title"] == self.choice),
            self.choice,
        )
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", choice):
            raise SharePointConflict(
                "Check the choice field name before generating formulas."
            )
        layout = self.layout(choice)
        # Preserve field settings and other unrelated content-type options.
        layout["bodyJSONFormatter"] = {
            **(current.get("bodyJSONFormatter") or {}),
            **layout["bodyJSONFormatter"],
        }
        relevant = {col.name for col in columns}
        snapshot = tuple(
            sorted(
                (f["InternalName"], f["SchemaXml"])
                for f in fields
                if f["Title"] in relevant or f["InternalName"] == "Title"
            )
        )
        settings = tuple(
            sorted((name, link["Required"]) for name, link in visible.items())
        )
        proposed = current | layout
        layout_tag = None
        if current != proposed:
            path = base + f"/contenttypes('{ct['StringId']}')"
            layout_tag = self.client.checked_version(ct, path, CT_KEYS)
            if not layout_tag:
                snapshots[path] = ct
        return ListFormPlan(
            list_id,
            library,
            ct["StringId"],
            changes,
            current,
            proposed,
            (snapshot, settings),
            layout_tag,
            snapshots,
        )

    def apply(self, plan: ListFormPlan, *, allow_unversioned: bool = False):
        """Recheck the preview. Opt in only after reviewing its unversioned settings."""
        if self.plan() != plan:
            raise SharePointConflict(
                "List settings changed after the preview. Run check again."
            )
        self._apply_verified(plan, allow_unversioned=allow_unversioned)

    def _apply_verified(self, plan: ListFormPlan, *, allow_unversioned=False):
        if not allow_unversioned:
            plan.require_versions()
        columns = {c.name: c for c in self.columns}
        written = {}
        pending = plan._unversioned_settings.copy()
        for i, change in enumerate(plan.columns):
            body = change.body
            column = columns[change.name]
            if change.method == "update":
                body = {"__metadata": {"type": "SP.Field" + column.kind}, **body}
            path = change.resource
            if path in pending:
                self.client.write_form_setting(
                    change.endpoint, body, fields=FIELD_KEYS, expected=pending[path]
                )
                # Verify each edit before continuing, including chained visibility changes.
                try:
                    actual = self.client.request(path + "?$select=" + FIELD_KEYS)
                    remaining = column_changes(
                        column, [actual], plan.library_id, path.partition("/fields(")[0]
                    )
                except _READ_ERRORS as exc:
                    raise SharePointUnconfirmed(
                        "Cannot verify the field. Run check."
                    ) from exc
                if actual.get("Id") != pending[path]["Id"] or remaining != [
                    c for c in plan.columns[i + 1 :] if c.resource == path
                ]:
                    raise SharePointUnconfirmed(
                        "Field differs after update. Run check."
                    )
                pending[path] = actual
                continue
            # A versioned field may only continue with the tag returned by our write.
            version = written.get(change.name, change.etag)
            if change.name in written and not version:
                raise SharePointUnconfirmed(
                    "Missing updated field version. Run check again."
                )
            write = self.client.merge if change.method == "update" else self.client.post
            written[change.name] = write(change.endpoint, body, etag=version)
        if plan.columns:
            # Adding a field can change the content type version. Never broaden consent.
            plan = self.verify(plan, published=False)
            if plan._unversioned_settings.keys() - pending.keys():
                plan.require_versions()
        if plan.layout != plan.previous:
            path = (
                f"/web/lists(guid'{plan.list_id}')/contenttypes('{plan.content_type}')"
            )
            body = {
                "__metadata": {"type": "SP.ContentType"},
                "ClientFormCustomFormatter": json.dumps(plan.layout),
            }
            if plan.layout_etag:
                self.client.merge(path, body, etag=plan.layout_etag)
            else:
                self.client.write_form_setting(
                    path,
                    body,
                    fields=CT_KEYS,
                    expected=plan._unversioned_settings[path],
                )
            self.verify(plan, published=True)

    def verify(self, plan: ListFormPlan, *, published: bool):
        try:
            current = self.plan()
        except _READ_ERRORS as exc:
            raise SharePointUnconfirmed(
                "Readback failed. Run check before retrying."
            ) from exc
        expected = plan.layout if published else plan.previous
        if (
            (current.list_id, current.library_id, current.content_type)
            != (plan.list_id, plan.library_id, plan.content_type)
            or current.previous != expected
            or current.layout != plan.layout
            or current.columns
        ):
            raise SharePointUnconfirmed(
                "Readback differs from the preview. Run check before retrying."
            )
        return current


__all__ = ["Column", "ListForm", "ListFormPlan", "field_xml"]
