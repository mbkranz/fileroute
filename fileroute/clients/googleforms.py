"""Google Forms v1 creation, publication and responses through a borrowed Drive client."""

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeGuard

from fileroute.clients.googledrive import GoogleDriveClient, GoogleMimeTypes
from fileroute.exceptions import GoogleApiError
from fileroute.forms import FormCreationUnconfirmed, FormSchema, _checkpoint
from fileroute.models import Location, ServiceType
from fileroute.resolution import relative_path

_API = "https://forms.googleapis.com/v1/forms"


def _rejected(error: Exception) -> TypeGuard[GoogleApiError]:
    return (
        isinstance(error, GoogleApiError)
        and error.status_code in range(400, 500)
        and error.status_code != 408
    )


def _request(drive, method, suffix="", **kwargs):
    response = drive._request(
        method, _API + suffix, sensitive=True, allow_redirects=False, **kwargs
    )
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("Missing Google form response")
    return data


def _place(drive, key, name, parent):
    file = drive.get_from_id(key)
    if (
        file.id != key
        or file.name != name
        or file.mime_type != GoogleMimeTypes.FORM.value
        or not file.parent_id
    ):
        raise ValueError("Unexpected new Drive item")
    if file.parent_id != parent:
        file.move(parent)


def _read(drive, key, info, published=False):
    data = _request(drive, "GET", "/" + key)
    state = data.get("publishSettings", {}).get("publishState")
    if (
        data.get("formId") != key
        or data.get("linkedSheetId")
        or any(data.get("info", {}).get(k) != v for k, v in info.items())
        or not isinstance(state, dict)
        or type(state.get("isPublished", False)) is not bool
        or state.get("isPublished", False)
        is not state.get("isAcceptingResponses", False)
        or (published is not None and state.get("isPublished", False) is not published)
    ):
        raise ValueError(
            "Unexpected Google form identity, linkage or publication state"
        )
    return data


def _verify(data, batch):
    # The router is inserted last at index zero. JSON may omit false defaults.
    items = []
    for request in batch["requests"]:
        if "createItem" in request:
            op = request["createItem"]
            items.insert(op["location"]["index"], op["item"])
    actual = data.get("items", [])
    for item in actual:
        if "questionItem" in item:
            question = item["questionItem"]["question"]
            question.setdefault("required", False)
            if "textQuestion" in question:
                question["textQuestion"].setdefault("paragraph", False)
            if not item.get("description"):
                item["description"] = ""
    if (
        actual != items
        or data.get("settings", {}).get("emailCollectionType") != "VERIFIED"
    ):
        raise ValueError("Google form questions or settings differ from the plan")


@dataclass(frozen=True)
class GoogleForms:
    """Use caller-supplied eligible choices per branch for one lookup question."""

    lookup: str
    choices: dict[str, list[str]]

    @staticmethod
    def destination(target: Location) -> tuple[dict, str]:
        """Validate and return the authored Drive scope and relative form path."""
        scope = target.model_dump(
            by_alias=True, include={"drive", "drive_id", "root_id"}, exclude_none=True
        )
        path = target.path or ""
        if (
            target.service_type != ServiceType.GOOGLE_DRIVE
            or target.entity_type != "Form"
            or len(scope) != 1
            or not all(s.strip() for s in scope.values())
            or target.uri
            or not path
            or path != relative_path(path)
            or any(not part.strip() for part in path.split("/"))
            or "://" in path
        ):
            raise ValueError(
                "Google form requires one drive, driveId or rootId and a relative file path"
            )
        if target.service_id is not None and not re.fullmatch(
            r"[A-Za-z0-9_-]+", target.service_id
        ):
            raise ValueError("Invalid Google form ID")
        if target.source_locator()[0] != ("serviceId" if target.service_id else "path"):
            raise ValueError("A bound form requires locateBy: serviceId")
        return scope, path

    @staticmethod
    def check_destination(drive: GoogleDriveClient, target: Location) -> str:
        """Return the verified parent ID using a borrowed Drive client.

        Resolve each folder before testing the final name. An existing file
        requires a matching bound Google form ID. This read reserves no name.
        """
        scope, path = GoogleForms.destination(target)
        parent_path, _, name = path.rpartition("/")
        parent = drive.get_item(Location(**scope, remotePath=parent_path))
        if not parent.is_directory or not parent.id:
            raise ValueError("Expected an existing Drive folder")
        try:
            item = parent.get_path(name)
        except FileNotFoundError:
            if target.service_id:
                raise ValueError("Bound form missing at intended destination") from None
        else:
            if (
                not target.service_id
                or item.id != target.service_id
                or item.parent_id != parent.id
                or item.name != name
                or getattr(item, "mime_type", None) != GoogleMimeTypes.FORM.value
            ):
                raise ValueError("Occupied destination or mismatched Google form ID")
        return parent.id

    def _checked(self, client, schema, target, published) -> dict:
        if not target.service_id:
            raise ValueError("Expected a bound Google form")
        plan = self.plan(schema, target)
        self.check_destination(client, target)
        info = {
            "title": schema.title,
            "documentTitle": plan["destination"]["path"].split("/")[-1],
        }
        form = _read(client, target.service_id, info, published)
        _verify(form, plan["batchUpdate"])
        return form

    def verify(
        self,
        client: GoogleDriveClient,
        schema: FormSchema,
        target: Location,
        *,
        published: bool = False,
    ) -> str:
        """Check placement, routing, verified collection and the expected state."""
        return self._checked(client, schema, target, published)["formId"]

    def publish(
        self, client: GoogleDriveClient, schema: FormSchema, target: Location
    ) -> str:
        """Open a verified bound draft once. Reconcile an uncertain write by reading."""
        form = self._checked(client, schema, target, None)
        key = form["formId"]
        if form["publishSettings"]["publishState"].get("isPublished"):
            return key
        try:
            _request(
                client,
                "POST",
                f"/{key}:setPublishSettings",
                json={
                    "publishSettings": {
                        "publishState": {
                            "isPublished": True,
                            "isAcceptingResponses": True,
                        }
                    },
                    "updateMask": "publishState",
                },
            )
        except (GoogleApiError, ValueError) as exc:
            if _rejected(exc):
                raise
        return self.verify(client, schema, target, published=True)

    def responses(
        self,
        client: GoogleDriveClient,
        schema: FormSchema,
        target: Location,
        *,
        response_id: str | None = None,
    ) -> list[dict]:
        """Read one response or all pages from an open form, checking for drift."""
        if response_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]+", response_id):
            raise ValueError("Invalid response ID")
        form = self._checked(client, schema, target, True)
        key, revision = form["formId"], form.get("revisionId")
        if not revision:
            raise ValueError("Missing Google form revision")
        path = f"/{key}/responses"
        rows: dict[str, dict] = {}
        tokens = set()
        token = None
        while True:
            if response_id:
                page = {"responses": [_request(client, "GET", f"{path}/{response_id}")]}
            else:
                page = _request(
                    client, "GET", path, params={"pageToken": token} if token else {}
                )
            batch = page.get("responses", [])
            if not isinstance(batch, list):
                raise ValueError("Invalid response page")
            for row in batch:
                identifier = row.get("responseId") if isinstance(row, dict) else None
                if (
                    not isinstance(identifier, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier)
                    or (response_id and identifier != response_id)
                    or row.get("formId", key) != key
                    or rows.setdefault(identifier, row) != row
                ):
                    raise ValueError("Invalid or conflicting Google response identity")
            token = page.get("nextPageToken")
            if token is None:
                break
            if not isinstance(token, str) or not token or token in tokens:
                raise ValueError("Invalid Google response pagination")
            tokens.add(token)
        if self._checked(client, schema, target, True).get("revisionId") != revision:
            raise ValueError("Google form changed during response read")
        return list(rows.values())

    def create(
        self,
        client: GoogleDriveClient,
        schema: FormSchema,
        target: Location,
        *,
        record: Callable[[str], None],
    ) -> str:
        """Create an unbound draft, checkpoint its ID, place and verify it once."""
        if target.service_id or not callable(record):
            raise ValueError("Expected an unbound form and a durable ID recorder")
        plan = self.plan(schema, target)
        parent = self.check_destination(client, target)
        info = plan["create"]["body"]["info"]
        batch = plan["batchUpdate"]
        key = None
        try:
            created = _request(
                client,
                "POST",
                params={
                    "unpublished": str(plan["create"]["params"]["unpublished"]).lower()
                },
                json=plan["create"]["body"],
            )
            identifier = created.get("formId")
            if not isinstance(identifier, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]+", identifier
            ):
                raise ValueError
            key = identifier
            _checkpoint(record, key)
            try:
                _place(client, key, info["documentTitle"], parent)
            except GoogleApiError as exc:
                if _rejected(exc):
                    raise
                # Resolve the exact bound path below after a lost move response.
            bound = target.model_copy(
                update={"service_id": key, "locate_by": "serviceId"}
            )
            if self.check_destination(client, bound) != parent:
                raise ValueError
            draft = _read(client, key, info)
            if draft.get("items") or not draft.get("revisionId"):
                raise ValueError
            batch["writeControl"]["requiredRevisionId"] = draft["revisionId"]
            try:
                _request(client, "POST", f"/{key}:batchUpdate", json=batch)
            except (GoogleApiError, ValueError) as exc:
                if _rejected(exc):
                    raise
            _verify(_read(client, key, info), batch)
            return key
        except (
            GoogleApiError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            FileNotFoundError,
        ) as exc:
            if _rejected(exc):
                raise GoogleApiError(
                    "Google rejected the form operation", status_code=exc.status_code
                ) from None
            raise FormCreationUnconfirmed(key) from None

    def plan(self, schema: FormSchema, target: Location) -> dict:
        """Create sections first, then insert the routing question at index zero.

        All non-final paths must end in a required radio choice that submits.
        Preserve the question IDs across label changes and option reordering.
        """
        scope, path = GoogleForms.destination(target)
        branches = schema.branches()
        key = schema.discriminator["propertyName"]
        ids = set()
        bindings = {}
        requests = [
            {
                "updateSettings": {
                    "settings": {"emailCollectionType": "VERIFIED"},
                    "updateMask": "emailCollectionType",
                }
            }
        ]

        def identifier(*parts):
            value = hashlib.sha256("\0".join(parts).encode()).hexdigest()[:8]
            if value in ids:
                raise ValueError("Duplicate Google Forms identifier")
            ids.add(value)
            return value

        def insert(item, index):
            requests.append({
                "createItem": {"item": item, "location": {"index": index}}
            })

        def question(kind, name, field, required, options=None):
            qid = identifier("question", kind, name)
            bindings[qid] = (kind or None, name)
            q = {"questionId": qid, "required": required}
            if options:
                q["choiceQuestion"] = {"type": "RADIO", "options": options}
            else:
                q["textQuestion"] = {"paragraph": field.maxLength > 255}
            return {
                "itemId": identifier("item", kind, name),
                "title": field.title,
                "description": field.description,
                "questionItem": {"question": q},
            }

        sections = {kind: identifier("section", kind) for kind in branches}
        order = sorted(
            branches, key=lambda kind: self.lookup not in branches[kind].required
        )
        for kind in order:
            row = branches[kind]
            if kind != order[-1] and self.lookup not in row.required:
                raise ValueError(
                    "Cannot prevent fall-through without a required routing choice"
                )
            insert(
                {"itemId": sections[kind], "title": kind, "pageBreakItem": {}},
                len(requests) - 1,
            )
            for name in sorted(row.properties, key=lambda n: n == self.lookup):
                if name == key:
                    continue
                field = row.properties[name]
                options = None
                if name == self.lookup:
                    values = self.choices.get(kind, [])
                    if (
                        not values
                        or len(set(values)) != len(values)
                        or any(
                            not v or not re.fullmatch(field.pattern or ".+", v)
                            for v in values
                        )
                    ):
                        raise ValueError(
                            f"Missing, invalid or duplicate choices for {kind}"
                        )
                    options = [
                        {"value": v, "goToAction": "SUBMIT_FORM"} for v in values
                    ]
                elif field.pattern:
                    raise ValueError(f"Unbound patterned question {name}")
                insert(
                    question(kind, name, field, name in row.required, options),
                    len(requests) - 1,
                )
        options = [
            {"value": kind, "goToSectionId": sid} for kind, sid in sections.items()
        ]
        insert(question("", key, schema.oneOf[0].properties[key], True, options), 0)
        return {
            "destination": {**scope, "path": path},
            "title": schema.title,
            "serviceId": target.service_id,
            "create": None
            if target.service_id
            else {
                "params": {"unpublished": True},
                "body": {
                    "info": {
                        "title": schema.title,
                        "documentTitle": path.split("/")[-1],
                    }
                },
            },
            "batchUpdate": {
                "writeControl": {"requiredRevisionId": "{revisionId}"},
                "requests": requests,
            },
            "questionFields": bindings,
        }


__all__ = ["GoogleForms"]
