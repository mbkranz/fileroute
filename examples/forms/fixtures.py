"""Small in-memory providers. No HTTP, browser, credentials, or persistent state."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID
from xml.etree import ElementTree as ET

from requests import Response, Timeout

from fileroute.clients.sharepointrest import SharePointRest


def google_items(batch):
    items = []
    for request in batch["requests"]:
        if "createItem" in request:
            op = request["createItem"]
            index = op["location"]["index"]
            if not 0 <= index <= len(items):
                raise ValueError("Invalid item position")
            items.insert(index, op["item"])
    return items


def sharepoint_fields(plan):
    return [
        ET.fromstring(op["parameters"]["SchemaXml"]) for op in plan["createFieldAsXml"]
    ]


class GoogleSession:
    """Exercise the real Drive traversal, move and Forms requests at the HTTP boundary."""

    def __init__(self):
        self.pages: dict[str | None, dict] = {}
        self.writes = []
        self.file: dict | None = None
        self.form: dict | None = None
        self.fail = None
        self.closed = False

    def close(self):
        self.closed = True

    def request(self, method, url, headers, timeout, params=None, json=None, **kwargs):
        assert headers["Authorization"] == "Bearer fixture"
        reply = Response()
        reply.status_code = 200
        drive = "https://www.googleapis.com/drive/v3/files"
        forms = "https://forms.googleapis.com/v1/forms"
        if method != "GET":
            self.writes.append(method + " " + url)
        if url.startswith(forms):
            assert kwargs["allow_redirects"] is False
        if url == drive:
            assert params
            assert params["driveId"] == "synthetic-drive"
            if "'synthetic-drive' in parents" in params["q"]:
                rows = [
                    dict(
                        id="folder",
                        name="Facilities",
                        mimeType="application/vnd.google-apps.folder",
                        parents=["synthetic-drive"],
                    )
                ]
            else:
                assert "'folder' in parents" in params["q"]
                rows = (
                    [self.file]
                    if self.file and self.file["parents"] == ["folder"]
                    else []
                )
            data = {"files": rows}
        elif url == forms and method == "POST":
            assert params == {"unpublished": "true"} and self.file is None
            assert json
            self.file = dict(
                id="draft",
                name=json["info"]["documentTitle"],
                parents=["root"],
                mimeType="application/vnd.google-apps.form",
            )
            self.form = dict(
                formId="draft",
                info=json["info"],
                revisionId="initial",
                publishSettings={"publishState": {}},
            )
            if self.fail == "create":
                raise Timeout("private")
            data = self.form
        elif url == drive + "/draft":
            if method == "PATCH":
                assert params and self.file and self.form
                assert (
                    params["addParents"] == "folder"
                    and params["removeParents"] == "root"
                )
                self.file["parents"] = ["folder"]
                self.form["revisionId"] = "placed"
                if self.fail == "move":
                    raise Timeout("private")
            data = self.file
        elif url == forms + "/draft" and method == "GET":
            data = self.form
        elif url == forms + "/draft:setPublishSettings":
            assert self.form and method == "POST" and json
            assert json["updateMask"] == "publishState"
            self.form["publishSettings"] = json["publishSettings"]
            if self.fail == "publish":
                raise Timeout("private")
            data = {}
        elif url == forms + "/draft/responses":
            assert method == "GET"
            data = self.pages[(params or {}).get("pageToken")]
        elif url == forms + "/draft/responses/one":
            assert method == "GET"
            data = self.pages[None]["responses"][0]
        elif url == forms + "/draft:batchUpdate" and method == "POST":
            assert self.form and json
            assert json["writeControl"] == {"requiredRevisionId": "placed"}
            if self.fail == "stale":
                reply.status_code = 400
                data = {"error": {"message": "private"}}
            else:
                self.form.update(
                    items=google_items(json),
                    settings=json["requests"][0]["updateSettings"]["settings"],
                )
                if self.fail == "batch":
                    raise Timeout("private")
                if self.fail == "missing":
                    self.form["items"].pop()
                data = {"formId": "draft"}
        else:
            raise AssertionError(url)
        reply._content = encode(data)
        return reply


def encode(data):
    return json.dumps(data).encode()


class ListRest:
    """Synthetic metadata behind the borrowed list REST interface."""

    def __init__(self):
        self.target = SimpleNamespace(
            origin="https://example.sharepoint.com",
            site="/sites/Synthetic",
            list_path="/sites/Synthetic/Lists/Reservations",
            library_path="/sites/Synthetic/Rooms",
        )
        self.library = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        self.key = None
        self.fields: list[dict] = [
            dict(
                Id=str(UUID(int=1)),
                InternalName="Title",
                Title="Title",
                TypeAsString="Text",
                Hidden=False,
                ReadOnlyField=False,
                Sealed=False,
                Required=True,
                SchemaXml='<Field Type="Text"/>',
            )
        ]
        self.ct = dict(
            StringId="0x0100ab",
            Hidden=False,
            ReadOnly=False,
            Sealed=False,
            ClientFormCustomFormatter="",
        )
        self.writes = []
        self.fail = None

    create_list = SharePointRest.create_list

    def lookup(self, path, base_type):
        assert path == self.target.list_path and base_type == 0
        return self.key

    def resolve(self, path, base_type):
        if base_type == 1:
            assert self.target.library_path == path
            return self.library
        return self.lookup(path, base_type)

    def create(self, path, payload):
        assert not self.key and path == "/web/lists" and payload["BaseTemplate"] == 100
        self.writes.append("list")
        self.key = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        return self.key

    def collection(self, path):
        assert self.key in path
        route = path.split("?")[0]
        if route.endswith("/fields"):
            return deepcopy(self.fields)
        if route.endswith("/contenttypes"):
            return [self.ct.copy()]
        assert route.endswith("/fieldlinks")
        return [
            dict(Name=f["InternalName"], Hidden=False, Required=f["Required"])
            for f in self.fields
        ]

    def checked_version(self, entity, path, fields):
        return None if self.fail == "etag" else f'"{len(self.writes)}"'

    def merge(self, path, payload, *, etag):
        assert etag == self.checked_version(None, path, None)
        if "/fields(" in path:
            assert self.fields[0]["Id"] in path
            self.fields[0].update(
                payload,
                SchemaXml=f'<Field Type="Text" MaxLength="{payload["MaxLength"]}"/>',
            )
            self.writes.append("Title")
        else:
            assert self.ct["StringId"] in path
            self.ct.update(payload)
            self.writes.append("layout")
            if self.fail == "layout":
                raise RuntimeError("lost response")

    def post(self, path, payload, *, etag=None):
        assert path.endswith("/fields/createfieldasxml")
        xml = payload["parameters"]["SchemaXml"]
        field = ET.fromstring(xml)
        name = field.get("Name")
        self.writes.append(name)
        self.fields.append(
            dict(
                Id=str(UUID(int=len(self.fields) + 1)),
                Indexed=field.get("Indexed") == "TRUE",
                InternalName=name,
                Title=name,
                TypeAsString=field.get("Type"),
                Hidden=False,
                ReadOnlyField=False,
                Sealed=False,
                Required=field.get("Required") == "TRUE",
                Description=field.get("Description"),
                SchemaXml=xml,
            )
        )
        if self.fail == "field":
            raise RuntimeError("lost response")
