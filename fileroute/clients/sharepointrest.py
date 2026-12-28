"""SharePoint list metadata transport. No access to list item contents."""

import json
import re
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

from fileroute.clients.sharepoint import SharePointClient
from fileroute.exceptions import GraphApiError, WriteUnconfirmed


class SharePointConflict(ValueError):
    """Configuration changed or the requested target is unsafe."""


class SharePointRejected(RuntimeError):
    """The server rejected a metadata write."""


class SharePointUnconfirmed(WriteUnconfirmed):
    """Verify the resource before any subsequent write."""


@dataclass(frozen=True)
class SharePointTarget:
    origin: str
    site: str
    list_path: str
    library_path: str

    def __post_init__(self):
        origin = urlsplit(self.origin)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.netloc != origin.hostname
            or origin.path
            or origin.query
            or origin.fragment
            or not self.list_path.startswith(self.site + "/Lists/")
            or not self.library_path.startswith(self.site + "/")
            or not re.fullmatch(r"/sites/[^/]+", self.site)
            or any(
                x in ("", ".", "..") or "\\" in x
                for path in [self.list_path, self.library_path]
                for x in path[1:].split("/")
            )
        ):
            raise ValueError("Invalid SharePoint site binding")
        SharePointClient.parse_list_url(self.list_uri)

    @property
    def list_uri(self) -> str:
        """Canonical list address under the verified tenant."""
        return self.origin + quote(self.list_path)

    @classmethod
    def from_urls(cls, list_uri: str, library_uri: str):
        """Bind a list and lookup library (or its child folder) to one HTTPS site."""
        url = urlsplit(list_uri)
        site = "/sites/" + SharePointClient.parse_list_url(list_uri)
        library = urlsplit(library_uri)
        path = unquote(library.path)
        if (
            url.netloc != url.hostname
            or library.scheme != "https"
            or library.netloc != url.netloc
            or library.query
            or library.fragment
            or not path.startswith(site + "/")
            or any(
                p in ("", ".", "..") or "\\" in p for p in path.strip("/").split("/")
            )
        ):
            raise ValueError("Use a library on the list's SharePoint site.")
        library = site + "/" + path[len(site) + 1 :].split("/")[0]
        return cls(
            "https://" + url.netloc, site, unquote(url.path).rstrip("/"), library
        )


def check_site(page, target: SharePointTarget) -> None:
    # Terminal input blocks Playwright's navigation events, so page.url can be stale.
    from playwright.sync_api import Error

    try:
        address = page.evaluate("location.origin + location.pathname")
    except Error:
        raise RuntimeError("Check the original SharePoint tab is still open.") from None
    url = urlsplit(address)
    if f"{url.scheme}://{url.netloc}" != target.origin or not (
        unquote(url.path).rstrip("/") + "/"
    ).casefold().startswith((target.site + "/").casefold()):
        raise SharePointConflict("The browser left the configured SharePoint target.")


def open_library_settings(page, target: SharePointTarget, library: str) -> None:
    """Open settings for a verified list or library ID on the signed-in site."""
    from playwright.sync_api import Error

    url = target.origin + quote(target.site) + "/_layouts/15/listedit.aspx?List="
    try:
        settings = page.context.new_page()
        settings.goto(
            url + quote("{" + str(UUID(library)) + "}"), wait_until="domcontentloaded"
        )
        check_site(settings, target)
    except Error:
        raise RuntimeError("Could not open SharePoint settings.") from None


@contextmanager
def sign_in(
    target: SharePointTarget, browser: str, *, wait_for_user: Callable[[], None]
):
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        raise ValueError(
            "Install Playwright and the requested browser before interactive sign-in."
        ) from None
    if browser not in {"msedge", "chrome", "chromium"}:
        raise ValueError("Unsupported browser")
    with sync_playwright() as pw:
        try:
            session = pw.chromium.launch(
                headless=False, channel=None if browser == "chromium" else browser
            )
        except Error:
            raise RuntimeError("Check the selected browser and installation.") from None
        try:
            try:
                page = session.new_context().new_page()
                url = target.origin + quote(target.site) + "/"
                page.goto(url, wait_until="domcontentloaded", timeout=120_000)
                wait_for_user()
                check_site(page, target)
            except Error:
                raise RuntimeError(
                    "Check interactive sign-in to the configured site."
                ) from None
            yield page
        finally:
            session.close()


def _transport_errors() -> tuple[type[Exception], ...]:
    # Browser automation is optional for offline generation and fixture tests.
    try:
        from playwright.sync_api import Error
    except ImportError:
        return (OSError,)
    return (OSError, Error)


# Requests run inside the signed-in tab. Never export cookies, follow redirects or run
# instructions from a schema, a response, or a login page.
_FETCH = """async ({origin,api,url,headers,body}) => {
  const endpoint = new URL(url);
  const site = new URL(api).pathname.slice(0,-5);
  if (location.origin !== origin || endpoint.origin !== origin ||
      !endpoint.pathname.startsWith(site + '/_api/') ||
      !(location.pathname + '/').toLowerCase().startsWith((site+'/').toLowerCase())) throw Error();
  const response = await fetch(url, {method:body === null ? 'GET':'POST',
    headers, body, mode:'same-origin',redirect:'error',credentials:'same-origin',
    cache:'no-store',signal:AbortSignal.timeout(60000)});
  const text = response.ok ? await response.text() : '';
  return [response.status,text,response.headers.get("ETag")];
}"""


def _etag(value: object) -> str | None:
    """Only a single resource tag can protect an edit. Never accept a wildcard."""
    if isinstance(value, str) and re.fullmatch(r'(?:W/)?"[^"\r\n]+"', value):
        return value
    return None


TITLE_ALIASES = frozenset({"LinkTitle", "LinkTitleNoMenu", "LinkTitle2"})


def is_computed_title_alias(field: dict) -> bool:
    return (
        field["TypeAsString"] == "Computed" and field["InternalName"] in TITLE_ALIASES
    )


def resource_version(entity: dict) -> str | None:
    return _etag(entity.get("@odata.etag") or entity.get("odata.etag"))


class SharePointRest:
    """Borrow a signed-in page for same-origin REST metadata operations."""

    def __init__(self, page, target: SharePointTarget):
        self.page = page
        self.target = target
        self.api = target.origin + quote(target.site) + "/_api"
        self.digest = None

    def _send(
        self,
        path: str,
        payload: dict | None = None,
        *,
        method="POST",
        etag: str | None = None,
        form_setting: bool = False,
    ) -> tuple[str, str | None]:
        headers = {"Accept": "application/json;odata=minimalmetadata"}
        body = None
        if payload is not None:
            if etag is not None or (
                method != "POST" and not (form_setting and method == "MERGE")
            ):
                if not etag or not _etag(etag):
                    raise SharePointConflict(
                        "Missing version for a conditional SharePoint write."
                    )
                headers["IF-MATCH"] = etag
            if not self.digest:
                self.digest = self.request("/contextinfo")["FormDigestValue"]
            headers["X-RequestDigest"] = self.digest
            headers["Content-Type"] = "application/json;odata=verbose"
            if method != "POST":
                headers["X-HTTP-Method"] = method
            body = json.dumps(payload) if payload else ""
        elif path == "/contextinfo":
            body = ""
        try:
            status, text, response_tag = self.page.evaluate(
                _FETCH,
                dict(
                    origin=self.target.origin,
                    api=self.api,
                    url=self.api + path,
                    headers=headers,
                    body=body,
                ),
            )
        except _transport_errors():
            if payload is not None:
                raise SharePointUnconfirmed(
                    "Write interrupted. Check the list before retrying."
                ) from None
            raise RuntimeError(
                "Cannot read list metadata. Check the browser sign-in."
            ) from None
        if not 200 <= status < 300:
            message = (
                f"SharePoint HTTP {status}. Check access and the configured target."
            )
            if payload is None:
                raise GraphApiError(message, status_code=status)
            if status == 412:
                raise SharePointConflict(
                    "SharePoint settings changed during sync (HTTP 412). Run check again."
                )
            if 400 <= status < 500 and status != 408:
                raise SharePointRejected(message)
            raise SharePointUnconfirmed(message)
        return text, _etag(response_tag)

    def request(self, path: str) -> dict:
        text, tag = self._send(path)
        try:
            record = json.loads(text)
        except ValueError:
            raise RuntimeError(
                "Expected SharePoint metadata. Check the browser sign-in."
            ) from None
        if tag and "value" not in record:
            record["odata.etag"] = tag
        return record

    def create(self, path: str, payload: dict) -> str:
        if path not in ("/web/lists", "/web/folders") and not re.fullmatch(
            r"/web/lists\(guid'[0-9a-f-]+'\)/views/add", path
        ):
            raise SharePointConflict("Unexpected SharePoint creation endpoint.")
        text, _ = self._send(path, payload)
        try:
            key = "UniqueId" if path == "/web/folders" else "Id"
            return str(UUID(json.loads(text)[key]))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise SharePointUnconfirmed(
                "Cannot confirm created resource ID. Run check."
            ) from None

    def delete(self, path: str, *, etag: str | None) -> None:
        if not re.fullmatch(
            r"/web/lists\(guid'[0-9a-f-]+'\)(/fields\(guid'[0-9a-f-]+'\))?", path
        ):
            raise SharePointConflict("Only a reviewed list or field can be removed.")
        self._send(path, {}, method="DELETE", etag=etag)

    def merge(self, path: str, payload: dict, *, etag: str | None) -> str | None:
        return self._send(path, payload, method="MERGE", etag=etag)[1]

    def _matching_detail(self, url: str, fields: str, expected: dict) -> dict:
        detail = self.request(url)
        if any(expected.get(k) != detail.get(k) for k in fields.split(",")):
            raise SharePointConflict("SharePoint metadata changed. Check again.")
        return detail

    def write_form_setting(
        self, path: str, payload: dict, *, fields: str, expected: dict
    ) -> None:
        """Recheck one explicitly approved form setting and retain any observed tag."""
        base = r"/web/lists\(guid'[0-9a-f-]{36}'\)/"
        field = base + r"fields\(guid'[0-9a-f-]{36}'\)"
        if not payload and re.fullmatch(
            field + r"/setShowIn(New|Edit)Form\((true|false)\)", path
        ):
            method = "POST"
        elif (
            re.fullmatch(field, path)
            and payload.keys()
            <= {
                "__metadata",
                "Title",
                "Required",
                "Description",
                "MaxLength",
                "Choices",
                "Indexed",
                "DefaultValue",
            }
        ) or (
            re.fullmatch(base + r"contenttypes\('0x01[0-9a-fA-F]*'\)", path)
            and set(payload) == {"__metadata", "ClientFormCustomFormatter"}
        ):
            method = "MERGE"
        else:
            raise SharePointConflict("Expected a form field or item layout.")
        url = path.partition("/setShow")[0] + "?$select=" + fields
        current = self._matching_detail(url, fields, expected)
        self._send(
            path,
            payload,
            method=method,
            etag=resource_version(current),
            form_setting=True,
        )

    def post(self, path: str, payload: dict, *, etag: str | None = None) -> str | None:
        if (
            not etag
            and not path.endswith("/fields/createfieldasxml")
            and not re.fullmatch(
                r"/web/lists\(guid'[0-9a-f-]+'\)/views\('[0-9a-f-]+'\)/viewfields/"
                r"(add|remove)viewfield\('[\w.]+'\)",
                path,
            )
        ):
            raise SharePointConflict(
                "Missing version for a conditional SharePoint write."
            )
        return self._send(path, payload, etag=etag)[1]

    def collection(self, path: str) -> list[dict]:
        data = self.request(path)
        if data.get("odata.nextLink") or data.get("@odata.nextLink"):
            raise SharePointConflict(
                "Incomplete list metadata. Stopped before using a partial page."
            )
        return data["value"]

    def resolve(self, path: str, base_type: int) -> str:
        param = quote(path.replace("'", "''"), safe="")
        record = self.request(
            "/web/GetList(@p)?@p='"
            + param
            + "'&$select=Id,BaseType,RootFolder/ServerRelativeUrl&$expand=RootFolder"
        )
        if (
            record["BaseType"] != base_type
            or record["RootFolder"]["ServerRelativeUrl"].rstrip("/").casefold()
            != path.casefold()
        ):
            raise SharePointConflict(
                "The resolved list or library does not match the configured path."
            )
        return str(UUID(record["Id"]))

    def lookup(self, path: str, base_type: int) -> str | None:
        try:
            return self.resolve(path, base_type)
        except GraphApiError as exc:
            if exc.status_code != 404:
                raise
        self.check_creation_title(path, base_type)
        return None

    def check_creation_title(
        self, path: str, base_type: int, *, replacing: str | None = None
    ) -> None:
        parent = self.target.site + ("/Lists/" if base_type == 0 else "/")
        title = path.removeprefix(parent)
        if not title.strip() or "/" in title or title in {".", ".."}:
            raise SharePointConflict("Check the configured SharePoint resource path.")
        if any(
            row["Title"].casefold() == title.casefold()
            and (not replacing or str(UUID(row["Id"])) != replacing)
            for row in self.collection("/web/lists?$select=Id,Title")
        ):
            raise SharePointConflict(
                "A list with this title exists. Check its URL and permissions."
            )

    @staticmethod
    def list_body(path: str, base_type: int) -> dict:
        """Use the configured path leaf for the list or library name."""
        body = {
            "__metadata": {"type": "SP.List"},
            "BaseTemplate": 101 if base_type else 100,
            "Title": path.rsplit("/", 1)[1],
        }
        if base_type:
            body["EnableVersioning"] = True
        return body

    def create_list(
        self, path: str, base_type: int, *, record: Callable[[str], None] | None = None
    ) -> str:
        if self.lookup(path, base_type) is not None:
            raise SharePointConflict(
                "SharePoint target already exists. Run check again."
            )
        created = self.create("/web/lists", SharePointRest.list_body(path, base_type))
        if record:
            record(created)
        try:
            if self.resolve(path, base_type) == created:
                return created
        except (GraphApiError, RuntimeError, ValueError, KeyError):
            pass
        raise SharePointUnconfirmed(
            "List created but not verified at the configured URL. Check Site contents before retrying."
        )

    def checked_version(self, entity: dict, endpoint: str, fields: str) -> str | None:
        """Require a resource tag and reject endpoints ignoring conditional reads.

        Never test support with a write. Conditional reads are a preflight only.
        An unavailable tag or inconclusive probe cannot establish protection.
        """
        url = endpoint + "?$select=" + fields
        tag = resource_version(entity)
        if not tag:
            tag = resource_version(self._matching_detail(url, fields, entity))
        if not tag:
            return None
        headers = {
            "Accept": "application/json;odata=minimalmetadata",
            "IF-MATCH": f'"{uuid4()}"',
        }
        try:
            status, _, _ = self.page.evaluate(
                _FETCH,
                dict(
                    origin=self.target.origin,
                    api=self.api,
                    url=self.api + url,
                    headers=headers,
                    body=None,
                ),
            )
        except _transport_errors():
            raise RuntimeError(
                "Could not check conditional reads on SharePoint."
            ) from None
        if status == 412:
            return tag
        if status not in (200, 400, 405, 501):
            raise RuntimeError(
                f"SharePoint HTTP {status} while checking conditional reads."
            )
        return None


__all__ = [
    "SharePointRest",
    "SharePointTarget",
    "SharePointConflict",
    "SharePointUnconfirmed",
    "SharePointRejected",
    "resource_version",
    "is_computed_title_alias",
    "sign_in",
    "check_site",
    "open_library_settings",
]
