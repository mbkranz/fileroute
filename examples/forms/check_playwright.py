"""Exercise Fileroute's actual Playwright REST boundary without opening a browser."""

import json
from urllib.parse import unquote

from examples.forms.fixtures import ListRest
from examples.forms.generate import PROVIDERS, ROOT
from fileroute.clients.sharepointforms import SharePointForms
from fileroute.clients.sharepointrest import SharePointRest, SharePointTarget
from fileroute.descriptor import load
from fileroute.forms import form_source


class Page:
    """Reply at page.evaluate, downstream of the digest, routing and ETag checks."""

    def __init__(self):
        self.db = ListRest()
        self.contexts = 0
        self.probes = 0

    def evaluate(self, script, args):
        db = self.db
        assert args["origin"] == db.target.origin
        base = args["origin"] + db.target.site + "/_api"
        assert args["url"].startswith(base + "/")
        path = args["url"][len(base) :]
        headers = args["headers"]
        assert "credentials:'same-origin'" in script and "redirect:'error'" in script
        if path == "/contextinfo":
            self.contexts += 1
            data = {"FormDigestValue": "synthetic"}
        elif args["body"] is not None:
            assert headers["X-RequestDigest"] == "synthetic"
            body = json.loads(args["body"])
            if path == "/web/lists":
                data = {"Id": db.create(path, body)}
            elif headers.get("X-HTTP-Method") == "MERGE":
                db.merge(path, body, etag=headers.get("IF-MATCH"))
                return 204, "", None
            else:
                db.post(path, body)
                data = {}
        elif "IF-MATCH" in headers:
            self.probes += 1
            return (200 if db.fail == "ignored" else 412), "", None
        elif path.startswith("/web/GetList("):
            name = unquote(path.split("'")[1])
            key = db.resolve(name, int(name == db.target.library_path))
            if not key:
                return 404, "", None
            data = dict(
                Id=key,
                BaseType=int(name == db.target.library_path),
                RootFolder=dict(ServerRelativeUrl=name),
            )
        elif path.startswith("/web/lists?"):
            data = {"value": []}
        elif "/fields(" in path:
            data = next(f.copy() for f in db.fields if f["Id"] in path)
        elif "/contenttypes(" in path and "/fieldlinks" not in path:
            assert db.ct["StringId"] in path
            data = db.ct.copy()
        else:
            data = {"value": db.collection(path)}
        if db.fail != "etag" and ("fields" in path or "contenttypes" in path):
            for item in data.get("value", [data]):
                item["odata.etag"] = f'"{len(db.writes)}"'
        return 200, json.dumps(data), None


def check():
    schema, targets = form_source(
        load(ROOT / "catalog.yaml"), "reservations", root=ROOT
    )
    target = targets["sharepoint"]
    page = Page()
    rest = SharePointRest(page, SharePointTarget(**vars(page.db.target)))
    saved = []
    assert target.service_type is not None
    client = PROVIDERS[target.service_type]
    assert isinstance(client, SharePointForms)
    key = client.create(rest, schema, target, record=saved.append)
    replay = target.model_copy(update={"service_id": key, "locate_by": "uri"})
    assert client.verify(rest, schema, replay) == key
    assert saved == [key] and page.contexts == 1 and page.probes == 3
    assert page.db.writes == ["list", "Title", "operation", "room", "notes", "layout"]
    print(
        "PASS  Fileroute SharePointRest with synthetic page, 1 digest, 3 conditional probes, 6 writes and read-only replay"
    )


if __name__ == "__main__":
    check()
