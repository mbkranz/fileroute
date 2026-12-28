from __future__ import annotations

import json
import mimetypes
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from urllib.parse import quote, unquote, urlparse

import requests

from fileroute.clients._http import graph_segment as _segment
from fileroute.clients._http import is_transient_status, retry_delay
from fileroute.clients._publication import BoundUpload, bind_tree
from fileroute.clients.base import BaseClient
from fileroute.clients.graphexcel import GraphExcelClient
from fileroute.exceptions import (
    GraphApiDriveError,
    GraphApiError,
    GraphApiSiteError,
    GraphAuthError,
    SharePointWriteUnconfirmed,
)
from fileroute.item import ServiceItem
from fileroute.models import Location, ServiceType
from fileroute.resolution import ResolvedLocation, relative_path, source_address

if TYPE_CHECKING:
    from fileroute.auth.microsoft import MicrosoftAuth


_IDENTITY_FIELDS = ["id", "name", "webUrl", "eTag"]
_FILE_FIELDS = [*_IDENTITY_FIELDS, "file", "folder", "remoteItem", "parentReference"]
_AUDIT_FIELDS = ["size", "createdDateTime", "lastModifiedDateTime"]


@dataclass(frozen=True)
class FileSnapshot:
    """Current bytes and portable audit metadata for the same observed file."""

    content: bytes
    metadata: dict[str, Any]


@dataclass(frozen=True)
class SharePointList:
    """Graph list identity. Library item operations can instead use a drive ID."""

    site_id: str
    list_id: str

    @property
    def endpoint(self) -> str:
        return f"https://graph.microsoft.com/v1.0/sites/{_segment(self.site_id)}/lists/{_segment(self.list_id)}"


class SharePointClient(BaseClient):
    """SharePoint / OneDrive client backed by the Microsoft Graph API.

    Supports both app-only (client credentials) and delegated auth via
    :class:`~fileroute.auth.microsoft.MicrosoftAuth`.

    Instantiate via a :class:`~fileroute.auth.microsoft.MicrosoftAuth` object::

        auth = MicrosoftAuth.from_app_only(tenant_id, client_id, client_secret)
        client = SharePointClient(auth, host_url="contoso.sharepoint.com")

        # Or from environment variables / .env file:
        client = SharePointClient.open()

    The *access_token* keyword argument is a low-level escape hatch kept for
    tests only; prefer :class:`~fileroute.auth.microsoft.MicrosoftAuth` in all
    production code.

    The class is registered as the ``"sharepoint"`` provider via the
    Selected by ServiceType through fileroute.clients.client_class_for.

    Microsoft Graph API reference:
        https://learn.microsoft.com/en-us/graph/api/resources/onedrive?view=graph-rest-1.0
    """

    service_type = ServiceType.SHAREPOINT

    def __init__(
        self,
        auth: "MicrosoftAuth | None" = None,
        host_url: str | None = None,
        *,
        access_token: str | None = None,
        session: requests.Session | None = None,
        timeout: int = 120,
    ):
        self.host_url = host_url or None

        if auth is not None and access_token is not None:
            raise ValueError("Provide either auth or access_token, not both.")

        if access_token is not None:
            self.access_token = access_token
        elif auth is not None:
            self.access_token = auth.access_token
        else:
            raise ValueError("SharePointClient requires either auth or access_token.")

        self._auth = auth
        self.auth_header = {"Authorization": f"Bearer {self.access_token}"}
        self._owns_session = session is None
        self.session = requests.Session() if session is None else session
        self.timeout = timeout

    @property
    def excel(self) -> GraphExcelClient:
        """Bind Excel workbooks using this client's delegated Graph session."""
        if getattr(self._auth, "app_only", False):
            raise GraphAuthError("Excel requires delegated Files.ReadWrite permissions")
        return GraphExcelClient(self._request)

    def close(self) -> None:
        """Close an internally created session; leave injected sessions open."""
        if self._owns_session:
            self.session.close()

    @classmethod
    def _open_default(cls, *, interactive: bool) -> Self:
        """Construct from environment variables / settings.

        Reads ``SHAREPOINT_AUTH_MODE``, ``AZURE_TENANT_ID``, ``AZURE_CLIENT_ID``,
        ``AZURE_CLIENT_SECRET``, and ``SHAREPOINT_HOST_URL`` from the environment
        or a ``.env`` file via
        :class:`~fileroute.auth.settings.MicrosoftAuthConfig`.
        """
        from fileroute.auth.settings import MicrosoftAuthConfig

        config = MicrosoftAuthConfig()
        auth = config.to_auth(interactive=interactive)
        return cls(auth=auth, host_url=config.host_url)

    def _request(
        self,
        method: str,
        url: str,
        *,
        error_cls: type[GraphApiError] = GraphApiDriveError,
        authenticated: bool = True,
        retry: bool = False,
        sensitive: bool = False,
        accept_redirect: bool = False,
        **kwargs: Any,
    ) -> requests.Response:
        """Translate transport errors; replay only explicitly safe operations.

        Presigned download URLs must not receive the Graph authorization header.
        Folder-creation POSTs are never replayed on ambiguous failures.
        """
        headers = kwargs.pop("headers", {})
        sensitive = sensitive or not authenticated
        if not authenticated:
            parsed = urlparse(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise GraphApiDriveError("Invalid preauthenticated provider address")
            if getattr(self.session, "headers", {}).get("Authorization"):
                headers = {**headers, "Authorization": None}
            if getattr(self.session, "cookies", None) or getattr(
                self.session, "headers", {}
            ).get("Cookie"):
                headers = {**headers, "Cookie": ""}
            kwargs["auth"] = lambda request: request
            kwargs["allow_redirects"] = False
        for attempt in range(4):
            request_headers = headers
            if authenticated:
                if self._auth is not None:
                    self.access_token = self._auth.get_access_token()
                    self.auth_header["Authorization"] = f"Bearer {self.access_token}"
                request_headers = {**self.auth_header, **headers}
            try:
                response = self.session.request(
                    method, url, headers=request_headers, timeout=self.timeout, **kwargs
                )
            except requests.RequestException as exc:
                error = error_cls(
                    "Microsoft Graph transport error"
                    if sensitive
                    else f"Request error when calling {url}: {exc}"
                )
                if retry and attempt < 3:
                    time.sleep(retry_delay(attempt + 1))
                    continue
                if not sensitive:
                    raise error from exc
                break
            if accept_redirect and response.status_code == 302:
                return response
            if 200 <= response.status_code < 300:
                return response
            if sensitive:
                if retry and attempt < 3 and is_transient_status(response.status_code):
                    time.sleep(retry_delay(attempt + 1))
                    continue
                raise error_cls(
                    f"Microsoft Graph returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            try:
                payload = response.json()
            except ValueError:
                payload = None
            error = error_cls(
                f"Microsoft Graph request failed: {url}: {response.status_code} "
                f"{response.reason}: {response.text}",
                status_code=response.status_code,
                response_text=response.text,
                response_json=payload if isinstance(payload, dict) else None,
                response_headers=dict(response.headers),
            )
            if retry and attempt < 3 and is_transient_status(error.status_code):
                time.sleep(retry_delay(attempt + 1, headers=error.response_headers))
                continue
            raise error
        else:
            raise AssertionError("Unreachable retry loop")
        raise error  # Outside the handler to omit sensitive exception details.

    def _request_json(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        sensitive: bool = False,
    ) -> dict[str, Any]:
        options: dict[str, Any] = (
            {"sensitive": True, "allow_redirects": False} if sensitive else {}
        )
        response_json = self._request(
            "GET", endpoint, params=params, retry=True, **options
        ).json()
        if not isinstance(response_json, dict):
            raise GraphApiDriveError("Invalid Microsoft Graph response")
        current_json = response_json
        seen_links = {endpoint}
        while "@odata.nextLink" in current_json:
            link = current_json["@odata.nextLink"]
            if (
                not isinstance(link, str)
                or link in seen_links
                or (
                    urlparse(link).scheme != "https"
                    or urlparse(link).netloc != "graph.microsoft.com"
                )
            ):
                raise GraphApiDriveError(
                    "Invalid or repeated Microsoft Graph continuation link"
                )
            seen_links.add(link)
            current_json = self._request("GET", link, retry=True, **options).json()
            if (
                not isinstance(current_json, dict)
                or not isinstance(current_json.get("value"), list)
                or not isinstance(response_json.get("value"), list)
            ):
                raise GraphApiDriveError("Invalid Microsoft Graph paginated response")
            response_json["value"].extend(current_json["value"])
        response_json.pop("@odata.nextLink", None)
        return response_json

    def get_site_id(self, site_name, *, host_url: str | None = None):
        host = host_url or self.host_url
        if not host:
            raise ValueError("Set SHAREPOINT_HOST_URL for site-name lookups")
        endpoint = f"https://graph.microsoft.com/v1.0/sites/{host}:/sites/{site_name}"
        site_data = self._request(
            "GET", endpoint, error_cls=GraphApiSiteError, retry=True
        ).json()
        if "id" not in site_data:
            raise GraphApiDriveError(
                f"Site found but no 'id' returned.\n"
                f"Site Name: {site_name}\n"
                f"Response JSON: {json.dumps(site_data, indent=2)}"
            )
        return site_data["id"]

    def list_site_drives(self, site_id: str) -> list[dict[str, Any]]:
        data = self._request_json(
            f"https://graph.microsoft.com/v1.0/sites/{site_id}/drives"
        )
        value = data.get("value")
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise GraphApiDriveError(f"Unexpected drives response for site '{site_id}'")
        return value

    def get_drive_id(self, site_id, drive_name: str | None = None):
        """
        Retrieves the default document drive associated with a SharePoint site.
        """
        if drive_name is not None:
            normalized_drive_name = drive_name.strip().strip("/")
            for drive in self.list_site_drives(site_id):
                drive_id = drive.get("id")
                if not isinstance(drive_id, str) or not drive_id.strip():
                    continue

                candidate_names = {
                    str(drive.get("name", "")).strip(),
                    str(drive.get("driveType", "")).strip(),
                }
                web_url = str(drive.get("webUrl", "")).strip()
                if web_url:
                    # Unquote the path to convert %20 back to spaces
                    decoded_path = unquote(urlparse(web_url).path)
                    candidate_names.add(Path(decoded_path).name)

                if normalized_drive_name in {
                    value for value in candidate_names if value
                }:
                    return drive_id

            raise GraphApiDriveError(
                f"Drive '{normalized_drive_name}' was not found for site '{site_id}'."
            )

        endpoint = f"https://graph.microsoft.com/v1.0/sites/{site_id}/drive"

        drive_data = self._request("GET", endpoint, retry=True).json()

        if "id" not in drive_data:
            raise GraphApiDriveError(
                f"Drive request succeeded but no 'id' field was returned.\n"
                f"Site ID: {site_id}\n"
                f"Response JSON:\n{json.dumps(drive_data, indent=2)}"
            )

        return drive_data["id"]

    @classmethod
    def parse_list_url(cls, url: str, *, host_url: str | None = None) -> str:
        """Validate a canonical list URL offline and return its decoded site name."""
        parsed = urlparse(url)
        path = unquote(parsed.path).rstrip("/")
        match = re.fullmatch(r"/sites/([^/]+)/Lists/([^/]+)", path)
        if (
            not match
            or parsed.scheme != "https"
            or (parsed.netloc != host_url if host_url else not cls.recognizes_url(url))
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.params
        ):
            raise ValueError(
                "Expected a canonical SharePoint list URL on the configured host"
            )
        _segment(match[1])
        _segment(match[2])
        return match[1]

    def resolve_list(self, url: str) -> SharePointList:
        """Resolve a canonical /sites/<site>/Lists/<name> URL on this tenant."""
        site = self.get_site_id(
            _segment(self.parse_list_url(url, host_url=self.host_url)),
            host_url=urlparse(url).hostname,
        )
        rows = self._request_json(
            f"https://graph.microsoft.com/v1.0/sites/{_segment(site)}/lists",
            params={"$select": "id,webUrl,list"},
            sensitive=True,
        )["value"]
        matches = [
            row
            for row in rows
            if unquote(row["webUrl"]).rstrip("/") == unquote(url).rstrip("/")
        ]
        if len(matches) != 1 or matches[0]["list"]["template"] != "genericList":
            raise ValueError("Check the configured list URL and list type.")
        return SharePointList(site, matches[0]["id"])

    def library_list_id(self, drive_id: str) -> str:
        """Identify the backing list for a document library lookup."""
        return self._request_json(
            f"https://graph.microsoft.com/v1.0/drives/{_segment(drive_id)}/list",
            params={"$select": "id"},
            sensitive=True,
        )["id"]

    def lookup_drive_item(self, library: SharePointList, item_id: str) -> dict:
        """Resolve a lookup's list item ID to its drive item and parent reference."""
        return self._request_json(
            f"{library.endpoint}/items/{_segment(item_id)}/driveItem",
            params={"$select": "id,parentReference"},
            sensitive=True,
        )

    def list_item_ids(
        self, source: SharePointList, field: str, value: str
    ) -> list[str]:
        """Read all matches for an indexed text field, following Graph pagination."""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field):
            raise ValueError("Expected an internal field name")
        escaped = value.replace("'", "''")
        rows = self._request_json(
            source.endpoint + "/items",
            params={"$select": "id", "$filter": f"fields/{field} eq '{escaped}'"},
            sensitive=True,
        )
        return [row["id"] for row in rows["value"]]

    def signed_in_user_id(self) -> str:
        """Identify the delegated Graph user. Application tokens cannot call /me."""
        user = self._request_json(
            "https://graph.microsoft.com/v1.0/me",
            params={"$select": "id"},
            sensitive=True,
        ).get("id")
        if not isinstance(user, str) or not user.strip():
            raise GraphApiDriveError("Missing delegated user ID")
        return user

    def create_list_item(self, source: SharePointList, fields: dict) -> None:
        """Post once. Reconcile by a unique indexed field before any retry."""
        if not fields:
            raise ValueError("Expected list item fields")
        try:
            self._request(
                "POST",
                source.endpoint + "/items",
                json={"fields": fields},
                sensitive=True,
                allow_redirects=False,
            )
        except GraphApiDriveError as exc:
            if (
                exc.status_code
                and 400 <= exc.status_code < 500
                and exc.status_code != 408
            ):
                raise
            raise SharePointWriteUnconfirmed(
                "Cannot confirm list item creation"
            ) from None

    def _list_item_endpoint(self, source: SharePointList | str, item_id: str) -> str:
        if isinstance(source, SharePointList):
            return f"{source.endpoint}/items/{_segment(item_id)}"
        return self._item_endpoint(source, item_id) + "/listItem"

    def get_list_item(
        self, source: SharePointList | str, item_id: str, fields: Iterable[str]
    ) -> dict:
        """Read fields and ETag by list/item IDs or by drive/drive-item IDs."""
        names = list(fields)
        if not names or any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in names
        ):
            raise ValueError("Expected internal field names")
        row = self._request_json(
            self._list_item_endpoint(source, item_id),
            params={
                "$select": "id,eTag,createdBy,createdDateTime",
                "$expand": f"fields($select={','.join(names)})",
            },
            sensitive=True,
        )
        if not isinstance(row.get("fields"), dict) or (
            isinstance(source, SharePointList) and row.get("id") != item_id
        ):
            raise GraphApiDriveError("Unexpected or incomplete SharePoint list item")
        return row

    def update_fields_if_match(
        self, source: SharePointList | str, item_id: str, fields: dict, etag: str
    ) -> None:
        """Patch once using the observed list item ETag. Read back to verify the result."""
        self._patch_if_match(
            self._list_item_endpoint(source, item_id) + "/fields", fields, etag
        )

    def move_if_match(
        self, drive_id: str, item_id: str, parent_id: str, etag: str
    ) -> None:
        """Request one same-drive move using the observed drive item ETag."""
        _segment(parent_id)
        self._patch_if_match(
            self._item_endpoint(drive_id, item_id),
            {"parentReference": {"id": parent_id}},
            etag,
        )

    def _patch_if_match(self, endpoint: str, data: dict, etag: str) -> None:
        if not etag or etag.strip() in ("", "*"):
            raise ValueError("An observed ETag is required")
        self._request(
            "PATCH",
            endpoint,
            headers={"If-Match": etag},
            json=data,
            sensitive=True,
            allow_redirects=False,
        )

    def resolve_column_names(
        self, drive_id: str, titles: Iterable[str]
    ) -> dict[str, str]:
        """Map exact visible library column titles to Graph field names.

        Read all pages on each call. Missing or ambiguous titles never fall
        back to internal names, which could select an unrelated column.
        """
        return {
            key: col["name"] for key, col in self.list_columns(drive_id, titles).items()
        }

    def column_definitions(self, source: SharePointList | str) -> list[dict]:
        """Read all pages, retaining duplicate display titles. Drive IDs select names only."""
        if isinstance(source, SharePointList):
            columns = self._request_json(
                source.endpoint + "/columns", sensitive=True
            ).get("value")
        else:
            columns = self._request_json(
                f"https://graph.microsoft.com/v1.0/drives/{_segment(source)}/list/columns",
                params={"$select": "displayName,name"},
            ).get("value")
        if not isinstance(columns, list):
            raise GraphApiDriveError("Invalid SharePoint column collection")
        for column in columns:
            if not isinstance(column, dict) or not isinstance(
                column.get("displayName"), str
            ):
                raise GraphApiDriveError("Invalid SharePoint column definition")
        return columns

    def list_columns(
        self, source: SharePointList | str, titles: Iterable[str]
    ) -> dict[str, dict]:
        """Return columns by display title. Drive IDs select library names only."""
        if isinstance(titles, str):
            raise TypeError("Pass a collection of column titles, not a single string")
        requested = set(titles)
        if not requested or any(
            not isinstance(t, str) or not t.strip() for t in requested
        ):
            raise ValueError("Provide at least one nonblank SharePoint column title")
        found = {}
        names = set()
        for column in self.column_definitions(source):
            title = column["displayName"]
            if title not in requested:
                continue
            name = column.get("name")
            if not isinstance(name, str) or not name.strip():
                raise GraphApiDriveError(f"Missing SharePoint field name for {title!r}")
            if title in found or name in names:
                raise GraphApiDriveError(f"Ambiguous SharePoint column: {title!r}")
            names.add(name)
            found[title] = column
        if missing := requested - found.keys():
            raise GraphApiDriveError(
                "Missing SharePoint columns: " + ", ".join(sorted(missing))
            )
        return found

    def get_item_metadata(
        self,
        drive: str,
        *,
        item_path: str | None = None,
        item_id: str | None = None,
        fields: list[str] | None = None,
    ):
        """
        get item metadata based on relative file path or item id within the drive
        """
        if fields is None:
            fields = [
                "id",
                "name",
                "folder",
                "file",
                "parentReference",
                "remoteItem",
                "webUrl",
                "lastModifiedDateTime",
            ]

        select_query = ",".join(fields)

        if item_id:
            endpoint = f"https://graph.microsoft.com/v1.0/drives/{drive}/items/{item_id}?$select={select_query}"
        else:
            normalized_itempath = str(item_path).strip() if item_path else "/"
            if not normalized_itempath:
                normalized_itempath = "/"
            if normalized_itempath == "/":
                endpoint = f"https://graph.microsoft.com/v1.0/drives/{drive}/root?$select={select_query}"
            else:
                if not normalized_itempath.startswith("/"):
                    normalized_itempath = f"/{normalized_itempath}"
                endpoint = f"https://graph.microsoft.com/v1.0/drives/{drive}/root:{quote(normalized_itempath, safe='/')}?$select={select_query}"

        return self._request_json(endpoint)

    def list_children(
        self, drive_id: str, item_id: str, *, fields: list[str] | None = None
    ) -> list[dict[str, Any]]:
        if fields is None:
            fields = [
                "id",
                "name",
                "folder",
                "file",
                "parentReference",
                "webUrl",
                "lastModifiedDateTime",
                "remoteItem",
            ]
        select_query = ",".join(fields)
        data = self._request_json(
            f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/"
            f"{item_id}/children",
            params={"$select": select_query},
        )
        value = data.get("value", [])
        if not isinstance(value, list):
            raise GraphApiDriveError(
                f"Unexpected children response for item '{item_id}'"
            )
        return value

    def scan_descendants(self, *, drive_id: str) -> list[dict[str, Any]]:
        data = self._request_json(
            f"https://graph.microsoft.com/v1.0/drives/{drive_id}/root/delta"
        )
        value = data.get("value", [])
        if not isinstance(value, list):
            raise GraphApiDriveError(
                f"Unexpected delta response for drive '{drive_id}'"
            )
        deduplicated: dict[str, dict[str, Any]] = {}
        for item in value:
            item_id = item.get("id")
            if item_id and "deleted" not in item:
                deduplicated[str(item_id)] = item
        return list(deduplicated.values())

    def resolve_descendant(
        self, *, drive_id: str, parent_path: str, name: str
    ) -> dict[str, Any]:
        item_path = f"/{parent_path.strip('/')}/{name}".replace("//", "/")
        return self.get_item_metadata(drive_id, item_path=item_path)

    def get_by_url(self, url: str) -> "SharePointItem":
        resolved = self._resolve_weburl(url)
        metadata = self.get_item_metadata(
            resolved["drive_id"], item_path=resolved["item_path"]
        )
        path = "" if resolved["item_path"] == "/" else resolved["item_path"].strip("/")
        return SharePointItem._from_api_response(
            metadata, self, path=path, drive_id=resolved["drive_id"]
        )

    @classmethod
    def recognizes_url(cls, url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in {"http", "https"} and (
            host == "sharepoint.com" or host.endswith(".sharepoint.com")
        )

    @classmethod
    def parse_location(
        cls, location: Location, *, source: bool = False
    ) -> ResolvedLocation:
        """Parse site paths, including Office /:w:/r/ links, without I/O.

        Path-bearing Office links use the same site/library address as direct
        URLs. Opaque sharing links still require a different resolution mechanism.
        """
        path = location.path
        parsed = urlparse(path or "")
        context: dict[str, str] = {}
        remote_path: str | None = None
        id_only = source and path is None and location.service_id is not None
        if id_only:
            pass
        elif path is None:
            raise ValueError("SharePoint location requires path or a scoped serviceId")
        elif cls.recognizes_url(path):
            parts = [part for part in parsed.path.split("/") if part]
            if (
                len(parts) >= 2
                and re.fullmatch(r":[A-Za-z]:", parts[0])
                and parts[1] == "r"
            ):
                parts = parts[2:]
            parts = [unquote(part) for part in parts]
            if len(parts) < 2 or parts[0].lower() != "sites":
                raise ValueError(
                    f"Cannot parse SharePoint site from URL: {location.path}"
                )
            context["site"] = parts[1]
            if len(parts) > 2:
                context["drive"] = parts[2]
                remote_path = relative_path("/".join(parts[3:]))
        elif not parsed.scheme:
            remote_path = relative_path(path)
        elif parsed.scheme not in {"http", "https"}:
            raise ValueError(
                f"SharePoint requires an HTTP URL or scoped path: {location.path}"
            )
        # Explicitly provided context is also accepted for a relative path.
        context.update({
            key: value
            for key in ("site", "site_id", "drive", "drive_id")
            if (value := getattr(location, key)) is not None and key not in context
        })
        if not parsed.scheme and not (
            context.get("site")
            or context.get("site_id")
            or (source and context.get("drive_id"))
        ):
            raise ValueError(
                f"SharePoint location requires driveId or site/siteId with drive: {path or location.service_id}"
            )
        if not parsed.scheme and not (context.get("drive") or context.get("drive_id")):
            raise ValueError(
                f"SharePoint path requires drive or driveId: {location.path}"
            )
        return ResolvedLocation(ServiceType.SHAREPOINT, remote_path, context=context)

    def _location_ids(
        self, location: Location, *, need_site_id: bool = False
    ) -> tuple[str | None, str]:
        site_id = location.site_id
        if not site_id and location.site and (need_site_id or not location.drive_id):
            host_url = self.host_url
            try:
                if location.path and self.recognizes_url(location.path):
                    self.host_url = urlparse(location.path).hostname or host_url
                site_id = self.get_site_id(location.site)
            finally:
                self.host_url = host_url
        drive_id = location.drive_id
        if not drive_id:
            if not site_id:
                raise ValueError(
                    f"SharePoint location needs site/siteId: {location.path}"
                )
            if not location.drive:
                if not location.path or not self.recognizes_url(location.path):
                    raise ValueError(
                        f"SharePoint location needs drive/driveId: {location.path}"
                    )
                drive_id = self.get_drive_id(site_id)
            else:
                drive_id = self.get_drive_id(site_id, drive_name=location.drive)
        return site_id, drive_id

    def get_from_id(
        self, item_id: str, *, drive_id: str, path: str = ""
    ) -> "SharePointItem":
        metadata = self.get_item_metadata(drive_id, item_id=item_id)
        return SharePointItem._from_api_response(
            metadata, self, path=path, drive_id=drive_id
        )

    def get_item(self, location: Location) -> "SharePointItem":
        if (
            location.locate_by is not None
            or location.uri is not None
            or (
                location.remote_path is None
                and not location.service_id
                and location.path is not None
                and (location.drive_id or location.drive)
                and not urlparse(location.path).scheme
            )
        ):
            address = source_address(location)
            if address is None or address.service_type != ServiceType.SHAREPOINT:
                raise ValueError("Expected a SharePoint source")
            location = address
        if location.service_id:
            _, drive_id = self._location_ids(location)
            return self.get_from_id(
                location.service_id, drive_id=drive_id, path=location.remote_path or ""
            )
        if location.drive_id or location.site or location.site_id:
            _, drive_id = self._location_ids(location)
            metadata = self.get_item_metadata(
                drive_id, item_path=location.remote_path or "/"
            )
            return SharePointItem._from_api_response(
                metadata, self, path=location.remote_path or "", drive_id=drive_id
            )
        return self.get_by_url(location.target_path())

    def resolve_location(self, location: Location) -> ResolvedLocation:
        if (
            location.uri
            or location.locate_by
            or (
                location.path
                and not location.remote_path
                and "://" not in location.path
                and not location.service_id
            )
        ):
            from fileroute.resolution import target_address

            location = target_address(location)
        site_id, drive_id = self._location_ids(location, need_site_id=True)
        item = self.get_item(location.model_copy(update={"drive_id": drive_id}))
        context = {
            key: value
            for key in ("site", "drive")
            if (value := getattr(location, key)) is not None
        }
        if site_id:
            context["site_id"] = site_id
        context["drive_id"] = drive_id
        return ResolvedLocation(
            ServiceType.SHAREPOINT,
            location.remote_path,
            item.id,
            "Directory" if item.is_directory else "File",
            context,
        )

    def get_from_path(
        self, *, site_name: str, item_path: str = "/", library_name: str | None = None
    ) -> "SharePointItem":
        normalized_library = library_name.strip(" /") if library_name else None
        normalized_library = normalized_library or None
        normalized_path = item_path.strip()
        parts = [part for part in normalized_path.strip("/").split("/") if part]
        if normalized_library is None and parts:
            normalized_library = parts.pop(0)
        relative_path = f"/{'/'.join(parts)}" if parts else "/"

        site_id = self.get_site_id(site_name)
        drive_id = self.get_drive_id(site_id, drive_name=normalized_library)
        metadata = self.get_item_metadata(drive_id, item_path=relative_path)
        path = "" if relative_path == "/" else relative_path.strip("/")
        return SharePointItem._from_api_response(
            metadata, self, path=path, drive_id=drive_id
        )

    def _resolve_weburl(self, url: str) -> dict[str, str]:
        if not self.recognizes_url(url):
            raise ValueError(f"Invalid SharePoint URL: {url}")
        location = Location(path=url)
        self.parse_location(location).apply(location)
        # Historical URL-only call sites use the default library for a site URL.
        location.drive = location.drive or "Shared Documents"
        site_id, drive_id = self._location_ids(location, need_site_id=True)
        assert site_id is not None and location.site is not None
        return {
            "site_name": location.site,
            "site_id": site_id,
            "drive_name": location.drive,
            "drive_id": drive_id,
            "item_path": f"/{location.remote_path}" if location.remote_path else "/",
        }

    def download_content(self, drive_id=None, item_id=None, download_url=None):
        """takes in the components needed to download content --

        drive id and item id -- uses Oauth to download
        download_url -- uses a presigned url (note: if on VPN, need to use this option - I think)

        """

        if download_url:
            response = self._request(
                "GET", download_url, authenticated=False, retry=True
            )
        elif drive_id and item_id:
            url = f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/{item_id}/content"
            response = self._request("GET", url, retry=True)
        else:
            raise GraphApiDriveError(
                "Need drive_id and item_id if not using download_url"
            )
        return response.content

    def _content_bytes(self, endpoint: str) -> bytes:
        """Follow Graph's download redirect without forwarding Graph credentials."""
        response = self._request(
            "GET",
            endpoint,
            sensitive=True,
            allow_redirects=False,
            accept_redirect=True,
            retry=True,
        )
        if response.status_code == 302:
            response = self._request(
                "GET",
                response.headers.get("Location", ""),
                authenticated=False,
                allow_redirects=False,
                retry=True,
            )
        if response.status_code != 200:
            raise GraphApiDriveError("Graph did not return complete file content")
        return response.content

    def latest_version(self, drive_id: str, item_id: str) -> dict:
        """Read the newest version metadata in Graph's newest-first order."""
        endpoint = self._item_endpoint(drive_id, item_id)
        rows = (
            self
            ._request(
                "GET",
                endpoint + "/versions",
                sensitive=True,
                retry=True,
                allow_redirects=False,
            )
            .json()
            .get("value")
        )
        if not rows or not isinstance(rows, list):
            raise GraphApiDriveError("Missing SharePoint version history")
        return self._version_metadata(rows[0])

    def read_current(self, location: Location) -> FileSnapshot:
        """Check identity, parent and ETag across a read without requesting history."""
        address = source_address(location)
        if address is None or address.service_type != ServiceType.SHAREPOINT:
            raise ValueError("Expected a SharePoint source")
        _, drive = self._location_ids(address)
        info = self.get_item_metadata(
            drive,
            item_path=address.remote_path,
            item_id=address.service_id,
            fields=[*_FILE_FIELDS, *_AUDIT_FIELDS, "createdBy", "lastModifiedBy"],
        )
        self._check_file(info, drive, expected_id=address.service_id)
        content = self._current_content(drive, info["id"], info)
        metadata = {k: info[k] for k in _IDENTITY_FIELDS + _AUDIT_FIELDS if k in info}
        parent = info["parentReference"]
        metadata["parentReference"] = {
            k: parent[k]
            for k in ("driveType", "driveId", "id", "path", "siteId")
            if k in parent
        }
        for actor in ("createdBy", "lastModifiedBy"):
            if isinstance(info.get(actor), dict):
                metadata[actor] = {
                    kind: {k: v[k] for k in ("id", "displayName", "email") if k in v}
                    for kind, v in info[actor].items()
                    if kind in ("user", "application", "device") and isinstance(v, dict)
                }
        return FileSnapshot(content, metadata)

    def download_current_version(
        self, drive_id: str, item_id: str, *, expected: dict
    ) -> tuple[dict, bytes]:
        """Return the latest version and bytes only for the previously observed file."""
        self._check_file(expected, drive_id, expected_id=item_id)
        return self.latest_version(drive_id, item_id), self._current_content(
            drive_id, item_id, expected
        )

    def _current_content(self, drive_id: str, item_id: str, expected: dict) -> bytes:
        data = self._content_bytes(self._item_endpoint(drive_id, item_id) + "/content")
        after = self.get_file_metadata(drive_id, item_id)
        if any(after.get(k) != expected.get(k) for k in _FILE_FIELDS):
            raise GraphApiDriveError(
                "SharePoint file changed during download", status_code=412
            )
        return data

    def download_version(
        self, drive_id: str, item_id: str, version_id: str
    ) -> tuple[dict[str, Any], bytes]:
        """Read an exact version, including a current version absent from the history endpoint."""
        endpoint = self._item_endpoint(drive_id, item_id)
        historical = endpoint + "/versions/" + _segment(version_id)
        try:
            metadata = self._request_json(historical, sensitive=True)
            return self._version_metadata(metadata, version_id), self._content_bytes(
                historical + "/content"
            )
        except GraphApiDriveError as exc:
            if exc.status_code != 404:
                raise
            before = self.get_file_metadata(drive_id, item_id)
            meta = self.latest_version(drive_id, item_id)
            if meta["id"] != version_id:
                raise
            return meta, self._current_content(drive_id, item_id, before)

    @staticmethod
    def _version_metadata(metadata, version_id=None):
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("id"), str)
            or not metadata["id"].strip()
            or (version_id is not None and metadata["id"] != version_id)
            or not isinstance(metadata.get("lastModifiedDateTime"), str)
        ):
            raise GraphApiDriveError(
                "Incomplete or mismatched SharePoint version metadata"
            )
        try:
            modified = datetime.fromisoformat(metadata["lastModifiedDateTime"])
        except ValueError:
            raise GraphApiDriveError("Invalid SharePoint version timestamp") from None
        if modified.utcoffset() is None:
            raise GraphApiDriveError(
                "SharePoint version timestamp requires a time zone"
            )
        return {key: metadata[key] for key in ("id", "lastModifiedDateTime")}

    @staticmethod
    def _item_endpoint(drive_id: str, item_id: str) -> str:
        return f"https://graph.microsoft.com/v1.0/drives/{_segment(drive_id)}/items/{_segment(item_id)}"

    def get_file_metadata(self, drive_id: str, item_id: str) -> dict:
        """Read a direct file by ID with its parent, ETag and web URL. No byte check."""
        info = self._request_json(
            self._item_endpoint(drive_id, item_id),
            params={"$select": ",".join(_FILE_FIELDS)},
            sensitive=True,
        )
        self._check_file(info, drive_id, expected_id=item_id)
        if not info.get("webUrl"):
            raise GraphApiDriveError("Missing SharePoint file URL")
        return info

    def file_in_folder(
        self, drive_id: str, folder_id: str, name: str
    ) -> SharePointItem:
        """Inspect an exact file by parent ID and name without creating or claiming it."""
        endpoint = self._item_endpoint(drive_id, folder_id) + ":/" + _segment(name)
        info = self._request_json(endpoint, sensitive=True)
        self._check_file(info, drive_id, folder_id, name)
        return SharePointItem._from_api_response(info, self, drive_id=drive_id)

    @staticmethod
    def _check_file(before, drive_id, folder_id=None, name=None, expected_id=None):
        item_id = before.get("id")
        binding = before.get("parentReference") or {}
        if (
            not isinstance(item_id, str)
            or not item_id.strip()
            or not item_id.isprintable()
            or not isinstance(binding, dict)
            or not before.get("eTag")
            or not isinstance(before.get("name"), str)
            or not before["name"]
            or (name is not None and before["name"] != name)
            or not isinstance(before.get("file"), dict)
            or "remoteItem" in before
            or "folder" in before
            or not binding.get("id")
            or (folder_id is not None and binding["id"] != folder_id)
            or binding.get("driveId") != drive_id
            or (expected_id is not None and expected_id != item_id)
        ):
            raise GraphApiDriveError("SharePoint file binding differs", status_code=409)

    def _upload_fragments(self, url: str, content: bytes) -> str:
        """Upload to a preauthenticated Graph session without replaying writes."""
        if not isinstance(url, str) or not url.startswith("https://"):
            raise GraphApiDriveError("Missing secure SharePoint upload URL")
        chunk_size = 10 * 320 * 1024
        for offset in range(0, len(content), chunk_size):
            end = min(offset + chunk_size, len(content))
            response = self._request(
                "PUT",
                url,
                authenticated=False,
                allow_redirects=False,
                headers={"Content-Range": f"bytes {offset}-{end - 1}/{len(content)}"},
                data=content[offset:end],
            )
            if end < len(content):
                if response.status_code != 202 or response.json().get(
                    "nextExpectedRanges"
                ) != [f"{end}-"]:
                    raise GraphApiDriveError(
                        "Unexpected SharePoint fragment acknowledgement"
                    )
            elif response.status_code in (200, 201):
                return response.json()["id"]
            else:
                raise GraphApiDriveError("Unexpected SharePoint upload acknowledgement")
        raise ValueError("Empty upload")

    def replace_file_if_match(
        self, drive_id: str, expected: dict, content: bytes
    ) -> tuple[dict, str]:
        """Replace one observed file via Graph createUploadSession with If-Match.

        Return stable item metadata and the version ID after reading back the
        exact bytes in the original folder. Reconcile a lost reply without replay.
        """
        self._check_file(expected, drive_id)
        tag = expected["eTag"]
        if (
            not isinstance(tag, str)
            or tag.strip() in ("", "*")
            or not isinstance(content, bytes)
            or not content
        ):
            raise ValueError("Expected a specific ETag and nonempty file bytes")
        item_id = expected["id"]
        session = self._request(
            "POST",
            self._item_endpoint(drive_id, item_id) + "/createUploadSession",
            headers={"If-Match": tag},
            json={},
            sensitive=True,
            allow_redirects=False,
        )
        try:
            url = session.json()["uploadUrl"]
        except (KeyError, TypeError, ValueError) as exc:
            raise GraphApiDriveError("Invalid SharePoint upload session") from exc
        if self.get_file_metadata(drive_id, item_id) != expected:
            raise GraphApiDriveError(
                "SharePoint file changed before upload", status_code=412
            )
        try:
            uploaded = self._upload_fragments(url, content)
        except (GraphApiDriveError, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, GraphApiDriveError) and exc.status_code in (
                400,
                401,
                403,
                409,
                412,
                413,
                415,
                422,
            ):
                raise
        else:
            if uploaded != item_id:
                raise SharePointWriteUnconfirmed(
                    "SharePoint returned a different file ID"
                )
        try:
            observed = self.get_file_metadata(drive_id, item_id)
            version, data = self.download_current_version(
                drive_id, item_id, expected=observed
            )
            if (
                observed["parentReference"] == expected["parentReference"]
                and observed["name"] == expected["name"]
                and observed["eTag"] != tag
                and data == content
            ):
                return observed, version["id"]
        except GraphApiDriveError as exc:
            raise SharePointWriteUnconfirmed(
                "Could not read back the SharePoint replacement"
            ) from exc
        raise SharePointWriteUnconfirmed(
            "SharePoint replacement differs from the expected file"
        )

    def create_file_if_absent(
        self,
        drive_id: str,
        folder_id: str,
        name: str,
        content: bytes,
        *,
        verify_content: bool = False,
    ) -> tuple["SharePointItem", bool]:
        """Return the item at the exact location and whether Graph confirmed creation.

        Never replace an existing file. An existing item or a lost upload response
        gives created=False. The caller must establish ownership before reuse.
        Set verify_content=True to require stable metadata and exact SHA-256
        readback, including for an existing item. Otherwise only identity and
        location are verified, so callers can apply format-specific checks.
        """
        if not isinstance(content, bytes) or not content:
            raise ValueError("Expected nonempty immutable binary content")
        if any(char in name for char in '"*:<>?|') or name.endswith((" ", ".")):
            raise ValueError("Expected a single SharePoint filename")
        folder = self._item_endpoint(drive_id, folder_id)
        target = folder + ":/" + _segment(name)

        def read(endpoint: str) -> dict:
            return self._request_json(endpoint, sensitive=True)

        parent = read(folder)
        if (
            parent.get("id") != folder_id
            or "folder" not in parent
            or "remoteItem" in parent
            or parent.get("parentReference", {}).get("driveId") != drive_id
        ):
            raise GraphApiDriveError(
                "SharePoint folder binding differs", status_code=409
            )

        def verified(before: dict, uploaded_id: str | None = None) -> SharePointItem:
            """Validate the item observed at the requested path before using its ID."""
            self._check_file(before, drive_id, folder_id, name, uploaded_id)
            item_id = before["id"]
            if not verify_content:
                return SharePointItem._from_api_response(
                    before, self, drive_id=drive_id
                )
            endpoint = self._item_endpoint(drive_id, item_id)
            digest = sha256(self._content_bytes(endpoint + "/content")).digest()
            after = read(target)
            fields = (
                "id",
                "eTag",
                "name",
                "parentReference",
                "file",
                "folder",
                "remoteItem",
            )
            if digest != sha256(content).digest() or any(
                after.get(k) != before.get(k) for k in fields
            ):
                raise GraphApiDriveError(
                    "Existing SharePoint content or identity differs", status_code=409
                )
            return SharePointItem._from_api_response(after, self, drive_id=drive_id)

        try:
            existing = read(target)
        except GraphApiDriveError as exc:
            if exc.status_code != 404:
                raise
        else:
            return verified(existing), False

        uploaded_id = None
        try:
            response = self._request(
                "POST",
                target + ":/createUploadSession",
                sensitive=True,
                allow_redirects=False,
                json={
                    "item": {"@microsoft.graph.conflictBehavior": "fail", "name": name}
                },
            )
            url = response.json()["uploadUrl"]
            uploaded_id = self._upload_fragments(url, content)
        except (GraphApiDriveError, KeyError, ValueError, TypeError) as exc:
            if isinstance(exc, GraphApiDriveError) and exc.status_code in (
                400,
                401,
                403,
                413,
                415,
                422,
            ):
                raise
            # The provider may have applied the write. Observe once, never replay.
        try:
            return verified(read(target), uploaded_id), uploaded_id is not None
        except GraphApiDriveError as exc:
            if exc.status_code == 409:
                raise
        raise SharePointWriteUnconfirmed(
            "Could not confirm the SharePoint file after upload"
        )

    def _put_file(self, url: str, local_file_path: str | Path) -> dict[str, Any]:
        local_path = Path(local_file_path)
        content_type = mimetypes.guess_type(local_path)[0] or "application/octet-stream"
        # Reopen the file for each attempt so a failed upload cannot replay an
        # exhausted stream. PUT content at a fixed path/item is replay-safe.
        for attempt in range(4):
            try:
                with local_path.open("rb") as stream:
                    return self._request(
                        "PUT", url, headers={"Content-Type": content_type}, data=stream
                    ).json()
            except GraphApiDriveError as exc:
                if attempt == 3 or not (
                    exc.status_code is None or is_transient_status(exc.status_code)
                ):
                    raise
                time.sleep(retry_delay(attempt + 1, headers=exc.response_headers))
        raise AssertionError("Unreachable retry loop")

    def create_file(
        self, *, site_name: str, folder_path: str, local_file_path: str | Path
    ) -> "SharePointItem":
        """Create or replace a file at a drive-relative folder path."""
        site_id = self.get_site_id(site_name)
        drive_id = self.get_drive_id(site_id)
        local_path = Path(local_file_path)
        remote_path = f"{folder_path.rstrip('/')}/{local_path.name}"
        payload = self._put_file(
            f"https://graph.microsoft.com/v1.0/drives/{drive_id}"
            f"/root:/{remote_path.lstrip('/')}:/content",
            local_path,
        )
        return SharePointItem._from_api_response(
            payload, self, path=remote_path.strip("/")
        )

    def update_file(
        self, *, site_name: str, folder_path: str, local_file_path: str | Path
    ) -> "SharePointItem":
        """Replace the content of an existing file."""
        site_id = self.get_site_id(site_name)
        drive_id = self.get_drive_id(site_id)
        local_path = Path(local_file_path)
        remote_path = f"{folder_path.rstrip('/')}/{local_path.name}"
        metadata = self.get_item_metadata(drive_id, item_path=remote_path)
        item_id = metadata.get("id")
        if not item_id:
            raise FileNotFoundError(
                f"File {remote_path!r} was not found in site {site_name!r}"
            )
        payload = self._put_file(
            f"https://graph.microsoft.com/v1.0/drives/{drive_id}"
            f"/items/{item_id}/content",
            local_path,
        )
        return SharePointItem._from_api_response(
            payload, self, path=remote_path.strip("/")
        )

    def upload_file(
        self,
        *,
        site_name: str,
        folder_path: str,
        local_file_path: str | Path,
        create_if_missing: bool = True,
    ) -> "SharePointItem":
        """Update a file, optionally creating it when it does not exist."""
        try:
            return self.update_file(
                site_name=site_name,
                folder_path=folder_path,
                local_file_path=local_file_path,
            )
        except GraphApiDriveError as exc:
            if exc.status_code != 404:
                raise
        except FileNotFoundError:
            pass

        if not create_if_missing:
            remote_path = f"{folder_path.rstrip('/')}/{Path(local_file_path).name}"
            raise FileNotFoundError(
                f"File {remote_path!r} was not found in site {site_name!r}"
            )
        return self.create_file(
            site_name=site_name,
            folder_path=folder_path,
            local_file_path=local_file_path,
        )

    def _replace_file(
        self, location: Location, local_file_path: str | Path
    ) -> "SharePointItem":
        """Replace an exact file by ID within its verified drive."""
        item = self.get_item(location)
        if (
            not location.service_id
            or item.id != location.service_id
            or item.is_directory
            or not item._drive_id
        ):
            raise ValueError("SharePoint file binding differs from the selected target")
        payload = self._put_file(
            self._item_endpoint(item._drive_id, item.id) + "/content", local_file_path
        )
        return SharePointItem._from_api_response(payload, self, drive_id=item._drive_id)

    def _upload_item(self, address: Location) -> SharePointItem:
        try:
            return self.get_item(address)
        except GraphApiDriveError as exc:
            if exc.status_code != 404:
                raise
            raise FileNotFoundError(address.remote_path) from exc

    @classmethod
    def _validate_upload(
        cls, target: Location, relative: Path | None, payload: Path | None
    ) -> None:
        path = target.target_path()
        url = urlparse(path)
        if url.query or url.fragment:
            raise ValueError(
                "Upload needs a direct folder/file URL without a query or fragment"
            )
        if (url.hostname or "").split(".")[0] == "your-tenant" or (
            target.site or ""
        ).casefold() == "your-site":
            raise ValueError(
                "Replace the SharePoint placeholder target before uploading"
            )
        if payload is not None:
            cls._validate_payload(payload)
        if relative is not None:
            return
        name = unquote(url.path.rsplit("/", 1)[-1])
        if not name or name in {".", ".."} or "/" in name or "\\" in name:
            raise ValueError(f"Invalid remote file path: {target.path}")

    @staticmethod
    def _validate_payload(payload: Path) -> None:
        if payload.stat().st_size > 250_000_000:
            raise ValueError("SharePoint simple uploads support files up to 250 MB")

    def _bind_upload(
        self, address: Location, relative: Path | None, boundaries: tuple[Location, ...]
    ) -> BoundUpload:
        return bind_tree(self._upload_item, address, relative, boundaries)

    def _upload(self, target: BoundUpload, payload: Path) -> "SharePointItem":
        """Upload beneath a verified folder ID or a scoped provider path."""
        location, relative_path = target.address, target.remaining
        if relative_path is None:
            if location.service_id:
                return self._replace_file(location, payload)
            parent, _, name = (location.remote_path or "").rpartition("/")
            if not name:
                raise ValueError("Missing exact SharePoint file name")
            location = location.model_copy(update={"remote_path": parent})
            relative_path = Path(name)
        _, drive_id = self._location_ids(location)
        return self._upload_to_drive_folder(
            drive_id,
            location.remote_path or "",
            relative_path,
            payload,
            folder_id=location.service_id,
        )

    def _upload_to_drive_folder(
        self,
        drive_id: str,
        folder_path: str,
        relative: Path,
        local: str | Path,
        *,
        folder_id: str | None = None,
    ) -> "SharePointItem":
        relative = Path(relative)
        local = Path(local)
        if relative.is_absolute() or ".." in relative.parts or not relative.name:
            raise ValueError(f"Unsafe relative upload path: {relative}")
        folder = (
            self.get_item_metadata(drive_id, item_id=folder_id)
            if folder_id
            else self.get_item_metadata(drive_id, item_path=folder_path or "/")
        )
        if "folder" not in folder:
            raise ValueError(f"Publication destination is not a folder: {folder_path}")
        if folder_id and folder.get("id") != folder_id:
            raise ValueError(
                "Verified SharePoint folder ID differs from the selected target"
            )

        parent_id = folder["id"]
        for part in relative.parts[:-1]:
            folder_path = f"{folder_path}/{part}".strip("/")

            def read_child() -> dict[str, Any]:
                if folder_id:
                    # Stable target IDs survive folder renames and moves. Do
                    # not return to the old root-relative spelling after lookup.
                    return self._request_json(
                        f"https://graph.microsoft.com/v1.0/drives/{drive_id}"
                        f"/items/{parent_id}:/{quote(part, safe='')}"
                    )
                return self.get_item_metadata(drive_id, item_path=folder_path)

            try:
                child = read_child()
            except GraphApiDriveError as exc:
                if exc.status_code != 404:
                    raise
                try:
                    response = self._request(
                        "POST",
                        f"https://graph.microsoft.com/v1.0/drives/{drive_id}/items/{parent_id}/children",
                        headers={"Content-Type": "application/json"},
                        json={
                            "name": part,
                            "folder": {},
                            "@microsoft.graph.conflictBehavior": "fail",
                        },
                    )
                except GraphApiDriveError as error:
                    if error.status_code != HTTPStatus.CONFLICT:
                        raise
                    child = read_child()
                else:
                    child = response.json()
            if "folder" not in child:
                raise ValueError(f"Upload path is occupied by a file: {folder_path}")
            if folder_id and (
                not isinstance(child.get("id"), str)
                or not child["id"]
                or child.get("name") != part
                or child.get("parentReference", {}).get("id", parent_id) != parent_id
            ):
                raise ValueError(f"Invalid SharePoint child folder metadata: {part!r}")
            parent_id = child["id"]

        remote_path = f"{folder_path}/{relative.name}".strip("/")
        destination = (
            f"items/{parent_id}:/{quote(relative.name, safe='')}"
            if folder_id
            else f"root:/{quote(remote_path, safe='/')}"
        )
        payload = self._put_file(
            f"https://graph.microsoft.com/v1.0/drives/{drive_id}"
            f"/{destination}:/content",
            local,
        )
        return SharePointItem._from_api_response(
            payload, self, path=None if folder_id else remote_path, drive_id=drive_id
        )


__all__ = ["FileSnapshot", "SharePointClient", "SharePointItem", "SharePointList"]


class SharePointItem(ServiceItem):
    """A SharePoint file or folder item backed by Microsoft Graph."""

    def __init__(
        self,
        client: "SharePointClient",
        api_payload: dict[str, Any] | None = None,
        path: str | None = None,
        id: str | None = None,
        name: str | None = None,
        source_url: str | None = None,
        parent_id: str | None = None,
        is_folder: bool = False,
    ):
        self.client = client
        self._api_payload = api_payload or {}
        self._path = path
        self._id = id
        self._name = name
        self._source_url = source_url
        self._parent_id = parent_id
        self._is_folder = is_folder
        self._drive_id = (self._api_payload.get("parentReference") or {}).get("driveId")

    @property
    def drive_id(self) -> str | None:
        return self._drive_id

    @property
    def version(self) -> str | None:
        return self._api_payload.get("eTag")

    def _ancestor(self, parent_id: str) -> SharePointItem:
        if not self.drive_id:
            raise ValueError("Missing SharePoint drive ID")
        return self.client.get_from_id(parent_id, drive_id=self.drive_id)

    def check_discovery_root(self) -> None:
        if self._api_payload.get("remoteItem"):
            raise ValueError(
                "Declare the SharePoint shortcut's target folder as the discovery root"
            )

    def include_child(self, child: ServiceItem) -> bool:
        if not isinstance(child, SharePointItem):
            raise ValueError("Unexpected child provider")
        if child._api_payload.get("remoteItem"):
            return False
        if self.drive_id and self.drive_id != child.drive_id:
            raise ValueError(f"Invalid SharePoint drive for child {child.id!r}")
        return True

    def move(self, new_parent_id: str) -> "SharePointItem":
        raise NotImplementedError("Moving SharePoint items is not implemented")

    @classmethod
    def _from_api_response(
        cls,
        api_payload: dict[str, Any],
        client: "SharePointClient",
        current_rel_path: str = "",
        *,
        path: str | None = None,
        drive_id: str | None = None,
    ) -> "SharePointItem":
        is_folder = "folder" in api_payload
        parent_id = (api_payload.get("parentReference") or {}).get("id")

        if path is None:
            relative_path = str(api_payload.get("relative_path", "")).strip()
            path = relative_path or api_payload.get("name", "")
            if current_rel_path:
                path = f"{current_rel_path}/{path}".strip("/")

        item = cls(
            client=client,
            api_payload=api_payload,
            id=api_payload.get("id"),
            name=api_payload.get("name"),
            path=path,
            source_url=api_payload.get("webUrl"),
            parent_id=parent_id,
            is_folder=is_folder,
        )
        if drive_id and item._drive_id and drive_id != item._drive_id:
            raise GraphApiDriveError(
                f"Conflicting SharePoint drive ID for item {item.id!r}"
            )
        item._drive_id = item._drive_id or drive_id
        return item

    @property
    def id(self) -> str:
        return self._id or ""

    @property
    def name(self) -> str:
        return self._name or ""

    @property
    def path(self) -> str:
        return self._path or ""

    @property
    def service_type(self) -> ServiceType:
        return ServiceType.SHAREPOINT

    @property
    def source_url(self) -> str:
        return self._source_url or ""

    def source_metadata(self, source: Location | None = None) -> ResolvedLocation:
        parent = self._api_payload.get("parentReference") or {}
        context = {
            key: value
            for key, value in (
                ("drive_id", self._drive_id),
                ("site_id", parent.get("siteId")),
            )
            if isinstance(value, str) and value
        }
        parent_path = parent.get("path")
        path = None
        if isinstance(parent_path, str) and self._drive_id and self.name:
            match = re.fullmatch(r"/(?:drive|drives/([^/]+))/root:(/.*)?", parent_path)
            if match and (match[1] is None or unquote(match[1]) == self._drive_id):
                names = [unquote(part) for part in (match[2] or "").split("/") if part]
                names.append(self.name)
                if all(
                    part not in {".", ".."} and "/" not in part and "\\" not in part
                    for part in names
                ):
                    path = "/".join(names)
        return ResolvedLocation(
            self.service_type,
            path,
            self.id,
            "Directory" if self.is_directory else "File",
            context,
            self.source_url or None,
        )

    @property
    def is_directory(self) -> bool:
        return self._is_folder

    @property
    def children(self) -> list["ServiceItem"]:
        """Direct children of this directory; empty list for files."""
        if not self.is_directory:
            return []
        indexed = self._indexed_children()
        if indexed is not None:
            return indexed
        contents = self._api_payload.get("children")
        if contents is None:
            drive_id = self._drive_id
            if not drive_id:
                raise ValueError("Missing driveId in SharePoint folder metadata")
            contents = self.client.list_children(drive_id, self.id)

        child_items = [
            SharePointItem._from_api_response(
                child_payload,
                client=self.client,
                current_rel_path=self.path,
                drive_id=self._drive_id
                if not child_payload.get("remoteItem")
                else None,
            )
            for child_payload in contents
        ]
        return self._cache_children(child_items)

    def _scan_descendants(self) -> list["ServiceItem"]:
        if "children" in self._api_payload:
            return super()._scan_descendants()
        if not self._drive_id:
            raise ValueError("Missing driveId in SharePoint folder metadata")
        metadata_by_id = {
            str(entry["id"]): entry
            for entry in self.client.scan_descendants(drive_id=self._drive_id)
            if entry.get("id")
        }
        by_parent: dict[str, list[dict[str, Any]]] = {}
        for entry in metadata_by_id.values():
            parent_id = entry.get("parentReference", {}).get("id")
            if parent_id:
                by_parent.setdefault(str(parent_id), []).append(entry)

        descendants: list[ServiceItem] = []
        pending: list[tuple[SharePointItem, dict[str, Any]]] = [
            (self, child) for child in by_parent.get(self.id, [])
        ]
        while pending:
            parent, payload = pending.pop(0)
            item = SharePointItem._from_api_response(
                payload, client=self.client, current_rel_path=parent.path
            )
            descendants.append(item)
            pending.extend((item, child) for child in by_parent.get(item.id, []))
        return descendants

    def _resolve_children(self, name: str) -> list["ServiceItem"]:
        indexed = self._indexed_children()
        if indexed is not None:
            return [child for child in indexed if child.name == name]
        if not self._drive_id:
            return super()._resolve_children(name)
        try:
            payload = self.client._request_json(
                self.client._item_endpoint(self._drive_id, self.id)
                + ":/"
                + _segment(name)
            )
            if payload.get("parentReference", {}).get("id") != self.id:
                raise ValueError("SharePoint child differs from its expected parent")
        except GraphApiDriveError as exc:
            if exc.status_code == 404:
                return []
            raise
        item = SharePointItem._from_api_response(
            payload, client=self.client, current_rel_path=self.path
        )
        return [item]

    def refresh(self, *, include_children: bool = True) -> "SharePointItem":
        """Re-fetch the API payload (and optionally children) from Graph."""
        drive_id = self._api_payload.get("parentReference", {}).get("driveId")
        if not drive_id:
            raise ValueError(
                f"Missing driveId in SharePoint "
                f"{'folder' if self.is_directory else 'item'} metadata"
            )
        old_name = self.name
        old_path = Path(self.path)
        refreshed = self.client.get_item_metadata(drive_id, item_id=self.id)
        self._invalidate_traversal()
        self._api_payload = refreshed
        self._name = refreshed.get("name")
        if self.path and old_path.name == old_name:
            self._path = str(old_path.with_name(self.name)).replace("\\", "/")
        self._id = refreshed.get("id")
        self._source_url = refreshed.get("webUrl")
        self._is_folder = "folder" in refreshed
        self._parent_id = refreshed.get("parentReference", {}).get("id")
        self._drive_id = refreshed.get("parentReference", {}).get("driveId")
        return self

    def download(self, target: str | Path) -> None:
        """Download this item.

        Directories are walked recursively via :meth:`iter_files` and each
        leaf file is written relative to *target*.  Files are fetched via
        their Graph API download URL or a presigned URL.
        """
        if self.is_directory:
            super().download(target)
            return
        target = Path(target)
        if target.is_dir():
            target = target / self.name

        target.parent.mkdir(parents=True, exist_ok=True)
        drive_id = self._api_payload.get("parentReference", {}).get("driveId")
        if not drive_id:
            raise ValueError("Missing driveId in SharePoint item metadata")

        content = self.client.download_content(
            drive_id=drive_id,
            item_id=self.id,
            download_url=self._api_payload.get("@microsoft.graph.downloadUrl"),
        )
        target.write_bytes(content)
