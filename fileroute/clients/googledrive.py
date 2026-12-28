from __future__ import annotations

import json
import mimetypes
import re
import time
from collections.abc import Callable
from enum import Enum
from hashlib import sha256
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import Annotated, Any, Dict, Literal, Optional, Self, Union, cast
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pydantic
import requests
from google.auth.credentials import Credentials
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from fileroute.auth.google import GoogleAuth
from fileroute.clients._http import is_transient_status, retry_delay
from fileroute.clients._publication import BoundUpload, bind_tree
from fileroute.clients.base import BaseClient
from fileroute.clients.googlesheets import GoogleSheetsClient
from fileroute.exceptions import GoogleApiError, GoogleDriveError, WriteUnconfirmed
from fileroute.item import ServiceItem
from fileroute.models import Location, ServiceType
from fileroute.resolution import ResolvedLocation, relative_path, source_address

GDriveKind = Annotated[
    Literal["drive", "file"], BeforeValidator(lambda v: v.replace("drive#", ""))
]


class GDriveApiFile(pydantic.BaseModel, validate_assignment=True):
    model_config = pydantic.ConfigDict()

    kind: Annotated[GDriveKind, Literal["file"]] = "file"
    id: Optional[str] = None
    name: Optional[str] = None
    mimeType: Optional[str] = None
    parents: list[str] = Field(default_factory=list)
    webViewLink: Optional[str] = None
    driveId: Optional[str] = None
    trashed: bool | None = None
    # Optional Drive observations, not downloaded-content integrity receipts.
    version: str | None = None
    headRevisionId: str | None = None
    modifiedTime: str | None = None
    md5Checksum: str | None = None
    sha256Checksum: str | None = None
    appProperties: dict[str, str] = Field(default_factory=dict)


class GDriveApiDrive(pydantic.BaseModel, validate_assignment=True):
    kind: Annotated[GDriveKind, Literal["drive"]] = "drive"
    id: Optional[str] = None
    name: Optional[str] = None


DRIVE_URL = "https://www.googleapis.com/drive/v3"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"

FOLDER_MIME = "application/vnd.google-apps.folder"


class GoogleMimeTypes(Enum):
    """Google-native MIME types."""

    DOC = "application/vnd.google-apps.document"
    SHEET = "application/vnd.google-apps.spreadsheet"
    SLIDE = "application/vnd.google-apps.presentation"
    DRAW = "application/vnd.google-apps.drawing"
    FORM = "application/vnd.google-apps.form"
    JAM = "application/vnd.google-apps.jam"
    APP = "application/vnd.google-apps.script"
    SHORT = "application/vnd.google-apps.shortcut"


DEFAULT_EXPORTS = {
    GoogleMimeTypes.DOC.value: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    GoogleMimeTypes.SHEET.value: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    GoogleMimeTypes.SLIDE.value: "application/pdf",
    GoogleMimeTypes.DRAW.value: "application/pdf",
    GoogleMimeTypes.FORM.value: "application/pdf",
    GoogleMimeTypes.JAM.value: "application/pdf",
    GoogleMimeTypes.APP.value: "application/zip",
}

ALT_EXPORTS = {
    "docx": "application/pdf",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv",
    "pdf": "application/pdf",
}


def _ambiguous_write(error: GoogleDriveError) -> bool:
    """Read back the exact target after a timeout, rate limit or server failure."""
    status = error.status_code
    return (
        status in (None, HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS)
        or status >= 500
    )


class GoogleDriveClient(BaseClient):
    """ID-first Google Drive operations. Borrowed sessions remain caller-owned."""

    export_formats = DEFAULT_EXPORTS
    service_type = ServiceType.GOOGLE_DRIVE
    api_error_cls = GoogleDriveError
    file_fields = list(GDriveApiFile.model_fields.keys())
    _multipart_limit = 5 * 1024 * 1024
    _upload_chunk_size = 8 * 1024 * 1024  # Drive requires multiples of 256 KiB.

    @property
    def sheets(self) -> GoogleSheetsClient:
        """Bind Sheets ranges without a Drive lookup, borrowing this client's session."""
        return GoogleSheetsClient(self._request)

    def __init__(
        self,
        auth: GoogleAuth | None = None,
        *,
        credentials: Credentials | None = None,
        session: requests.Session | None = None,
        timeout: int = 120,
    ) -> None:

        if auth is not None and credentials is not None:
            raise ValueError("Provide either auth or credentials, not both.")

        if credentials is not None:
            self._auth = GoogleAuth(credentials)
        elif auth is not None:
            self._auth = auth
        else:
            raise ValueError("GoogleDriveClient requires either auth or credentials.")

        self._owns_session = session is None
        self.session = requests.Session() if session is None else session
        self.timeout = timeout

    def close(self) -> None:
        """Close an internally created session; leave injected sessions open."""
        if self._owns_session:
            self.session.close()

    @property
    def _hdrs(self) -> dict[str, str]:
        if not self._auth._creds.valid:
            self.refresh()
        return {"Authorization": f"Bearer {self._auth.credentials.token}"}

    def refresh(self) -> None:
        self._auth.refresh()

    def _request(
        self, method: str, url: str, *, sensitive: bool = False, **kwargs
    ) -> requests.Response:
        headers = kwargs.pop("headers", {})
        merged_headers = {**self._hdrs, **headers}

        try:
            response = self.session.request(
                method=method,
                url=url,
                headers=merged_headers,
                timeout=self.timeout,
                **kwargs,
            )
        except requests.RequestException as exc:
            if sensitive:
                raise GoogleApiError("Google API transport error") from None
            raise self.api_error_cls(f"HTTP request failed: {exc}") from exc

        if sensitive and not 200 <= response.status_code < 300:
            raise GoogleApiError(
                f"Google API returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        if response.ok:
            return response

        try:
            payload = response.json()
        except ValueError:
            payload = None

        message = f"Google API request failed with status {response.status_code}"
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict) and error.get("message"):
                message = f"{message}: {error['message']}"

        raise self.api_error_cls(
            message,
            status_code=response.status_code,
            response_text=response.text,
            response_json=payload if isinstance(payload, dict) else None,
            response_headers=dict(response.headers),
        )

    @staticmethod
    def _write_stream_to_path(resp: requests.Response, output_path: str | Path) -> str:
        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as handle:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    handle.write(chunk)
        return str(destination)

    @staticmethod
    def _read_stream_to_bytes(resp: requests.Response) -> bytes:
        return b"".join(
            chunk for chunk in resp.iter_content(chunk_size=1024 * 1024) if chunk
        )

    @classmethod
    def _open_default(cls, *, interactive: bool) -> Self:
        """Construct from environment variables / settings.

        Reads ``GOOGLE_AUTH_MODE`` (and associated credentials) from the
        environment or a ``.env`` file.
        """
        from fileroute.auth.settings import GoogleAuthConfig

        return cls(auth=GoogleAuthConfig().to_auth(interactive=interactive))

    @staticmethod
    def _is_google_workspace_file(file_mime_type: str) -> bool:
        return file_mime_type in {mime.value for mime in GoogleMimeTypes}

    def list_files(
        self,
        folder_file_id: str | None = None,
        queries: list[str] | None = None,
        params: Dict[str, Any] | None = None,
        page_size: int = 100,
    ) -> list[GDriveApiFile]:
        """

        List all files the authenticated user has access to.

        References
        ---------
        [list api reference](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/list)
        [search files guide](https://developers.google.com/workspace/drive/api/guides/search-files)
        [query terms reference](https://developers.google.com/workspace/drive/api/guides/ref-search-terms)
        """
        files = []

        params = dict(params or {})
        queries = list(queries or [])

        fields = GDriveApiFile.model_fields.keys()
        if "fields" not in params:
            params["fields"] = (
                f"nextPageToken,incompleteSearch,files({', '.join(fields)})"
            )
        else:
            params["fields"] = f"nextPageToken,incompleteSearch,{params['fields']}"

        if "pageSize" not in params:
            params["pageSize"] = page_size
        params.setdefault("supportsAllDrives", "true")
        params.setdefault("includeItemsFromAllDrives", "true")

        if folder_file_id:
            queries.append(f"'{folder_file_id}' in parents")

        if queries:
            params["q"] = " and ".join(queries)
        page_token = None
        seen_tokens: set[str] = set()
        while True:
            if page_token:
                params["pageToken"] = page_token

            resp = self._request(
                "GET", f"{DRIVE_URL}/files", params=params.copy()
            ).json()
            if (
                not isinstance(resp, dict)
                or not isinstance(resp.get("files", []), list)
                or not isinstance(resp.get("incompleteSearch", False), bool)
            ):
                raise GoogleDriveError("Invalid Google Drive listing response")
            if resp.get("incompleteSearch"):
                raise GoogleDriveError("Google Drive returned an incomplete listing")
            files.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if page_token is None:
                break
            if (
                not isinstance(page_token, str)
                or not page_token
                or page_token in seen_tokens
            ):
                raise GoogleDriveError(
                    "Invalid or repeated Google Drive continuation token"
                )
            seen_tokens.add(page_token)

        return [GDriveApiFile.model_validate(f) for f in files]

    def list_children(
        self, parent_id: str, *, drive_id: str | None = None, name: str | None = None
    ) -> list[GDriveApiFile]:
        queries = [f"'{parent_id}' in parents", "trashed = false"]
        if name is not None:
            escaped_name = name.replace("\\", "\\\\").replace("'", "\\'")
            queries.append(f"name = '{escaped_name}'")
        params: dict[str, Any] = {"spaces": "drive", "corpora": "user"}
        if drive_id:
            params.update({"corpora": "drive", "driveId": drive_id})
        return self.list_files(queries=queries, params=params)

    def scan_descendants(self, *, drive_id: str | None = None) -> list[GDriveApiFile]:
        params: dict[str, Any] = {}
        if drive_id:
            params.update({"corpora": "drive", "driveId": drive_id})
        return self.list_files(queries=["trashed = false"], params=params)

    def resolve_descendant(
        self, *, parent_id: str, name: str, drive_id: str | None = None
    ) -> list[GDriveApiFile]:
        return self.list_children(parent_id, drive_id=drive_id, name=name)

    def list_drives(self, *, page_size: int = 100) -> list[GDriveApiDrive]:
        """List all Shared Drives the authenticated user has access to.

        References
        ----------

        [list drives api reference](https://developers.google.com/workspace/drive/api/reference/rest/v3/drives/list)

        """

        drives = []
        page_token = None
        seen_tokens: set[str] = set()

        while True:
            params: dict[str, str] = {
                "pageSize": str(page_size),
                "fields": f"nextPageToken,drives({', '.join(GDriveApiDrive.model_fields.keys())})",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token

            resp = self._request("GET", f"{DRIVE_URL}/drives", params=params).json()
            if not isinstance(resp, dict) or not isinstance(
                resp.get("drives", []), list
            ):
                raise GoogleDriveError("Invalid Google shared drive listing response")
            drives.extend(resp.get("drives", []))
            page_token = resp.get("nextPageToken")
            if page_token is None:
                break
            if (
                not isinstance(page_token, str)
                or not page_token
                or page_token in seen_tokens
            ):
                raise GoogleDriveError(
                    "Invalid or repeated Google shared drive continuation token"
                )
            seen_tokens.add(page_token)

        return [GDriveApiDrive.model_validate(f) for f in drives]

    def reserve_file_id(self) -> str:
        """Reserve one ID for a retryable binary file creation."""
        response = self._request(
            "GET",
            f"{DRIVE_URL}/files/generateIds",
            params={"count": 1, "space": "drive"},
        )
        ids = response.json().get("ids")
        if (
            not isinstance(ids, list)
            or len(ids) != 1
            or not isinstance(ids[0], str)
            or not ids[0]
        ):
            raise GoogleDriveError("Drive did not return one reserved ID")
        return ids[0]

    def current_user_email(self) -> str:
        """Return the effective Drive identity, including delegated credentials."""
        response = self._request(
            "GET",
            f"{DRIVE_URL}/about",
            params={"fields": "user(emailAddress)"},
            sensitive=True,
            allow_redirects=False,
        )
        try:
            email = response.json()["user"]["emailAddress"]
        except (ValueError, KeyError, TypeError):
            raise GoogleDriveError("Missing Drive account email") from None
        if not isinstance(email, str) or not email.strip():
            raise GoogleDriveError("Invalid Drive account email")
        return email

    def get_file_with_etag(self, file_id: str) -> tuple[GDriveApiFile, str | None]:
        response = self._request(
            "GET",
            f"{DRIVE_URL}/files/{file_id}",
            params={
                "supportsAllDrives": "true",
                "fields": ",".join(GDriveApiFile.model_fields),
            },
        )
        return GDriveApiFile.model_validate(response.json()), response.headers.get(
            "ETag"
        )

    def move_if_match(
        self, file_id: str, parent: str, destination: str, etag: str
    ) -> None:
        """Send one conditional move. Checked callers must verify provider support and outcome."""
        if not etag:
            raise ValueError("Drive conditional move requires a non-empty ETag")
        self._request(
            "PATCH",
            f"{DRIVE_URL}/files/{file_id}",
            headers={"If-Match": etag},
            params={
                "supportsAllDrives": "true",
                "addParents": destination,
                "removeParents": parent,
            },
            json={},
        )

    def get_file(self, file_id: str, **kwargs) -> GDriveApiFile:

        endpoint = f"{DRIVE_URL}/files/{file_id}"
        response = self._request(
            "GET",
            endpoint,
            params={
                "supportsAllDrives": "true",
                "fields": ",".join(GDriveApiFile.model_fields.keys()),
                **kwargs,
            },
        )

        return GDriveApiFile(**response.json())

    def read_binary_revision(
        self, file_id: str, revision_id: str, *, retain: bool = False
    ) -> bytes:
        """Read one retained Drive blob revision, never the current file by fallback.

        Pass the binary file's headRevisionId, not its metadata version. With
        retain=True, explicitly set keepForever if needed and verify the result.
        The caller decides retention policy and verifies the returned bytes.
        """
        if not all(
            re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in (file_id, revision_id)
        ):
            raise ValueError("Expected a Drive file ID and binary revision ID")
        endpoint = f"{DRIVE_URL}/files/{file_id}/revisions/{revision_id}"
        fields = {"fields": "id,keepForever,mimeType"}

        def retained() -> bool:
            data = self._request("GET", endpoint, params=fields).json()
            mime = data.get("mimeType")
            if (
                data.get("id") != revision_id
                or not mime
                or mime.startswith("application/vnd.google-apps.")
            ):
                raise GoogleDriveError("Expected the requested binary Drive revision")
            return data.get("keepForever") is True

        if not retained():
            if not retain:
                raise GoogleDriveError("Drive revision is not retained")
            try:
                self._request("PATCH", endpoint, json={"keepForever": True})
            except GoogleDriveError as exc:
                if not _ambiguous_write(exc):
                    raise
                # A lost response may still have committed the retention change.
            if not retained():
                raise GoogleDriveError("Could not confirm Drive revision retention")
        return self._request("GET", endpoint, params={"alt": "media"}).content

    def infer_export_mime_type(self, file_id: str) -> Optional[str]:
        file_metadata = self.get_file(file_id, fields="mimeType")
        source_mime = file_metadata.mimeType or ""
        return DEFAULT_EXPORTS.get(source_mime)

    def download_file(
        self,
        file_id: str,
        output_path: Optional[str] = None,
        mime_type: Optional[str] = None,
        acknowledge_abuse: bool = False,
        byte_range: Optional[str] = None,
        supports_all_drives: bool = True,
        **kwargs,
    ) -> Union[bytes, str]:
        def build_params():
            params = {
                "alt": "media",
                "supportsAllDrives": str(supports_all_drives).lower(),
            }
            if acknowledge_abuse:
                params["acknowledgeAbuse"] = "true"
            return params

        def build_headers():
            headers = dict(self._hdrs)
            if byte_range:
                headers["Range"] = byte_range
            return headers

        file_metadata = self.get_file(file_id, fields="mimeType")
        file_mime_type = file_metadata.mimeType or ""

        if self._is_google_workspace_file(file_mime_type):
            return self.export_file(
                file_id=file_id,
                mime_type=mime_type,
                output_path=output_path,
                supports_all_drives=supports_all_drives,
                **kwargs,
            )

        response = self._request(
            "GET",
            f"{DRIVE_URL}/files/{str(file_id)}",
            headers=build_headers(),
            params=build_params(),
            stream=True,
        )

        if output_path:
            return self._write_stream_to_path(response, output_path)

        return self._read_stream_to_bytes(response)

    def export_file(
        self,
        file_id: str,
        mime_type: Optional[str] = None,
        output_path: Optional[str] = None,
        supports_all_drives: bool = True,
        **kwargs,
    ) -> Union[bytes, str]:
        def build_params(target_mime: str):
            return {
                "mimeType": target_mime,
                "supportsAllDrives": str(supports_all_drives).lower(),
            }

        if mime_type is None:
            inferred_mime = self.infer_export_mime_type(file_id)
            if inferred_mime is None:
                raise ValueError(
                    f"Could not infer export MIME type for file {file_id}. "
                    "Please provide mime_type parameter explicitly."
                )
            mime_type = inferred_mime

        response = self._request(
            "GET",
            f"{DRIVE_URL}/files/{str(file_id)}/export",
            params=build_params(mime_type),
            stream=True,
        )

        if output_path:
            return self._write_stream_to_path(response, output_path)

        return self._read_stream_to_bytes(response)

    def create_file(
        self,
        name: str,
        parent_id: str,
        content: bytes | Path,
        mime_type: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        supports_all_drives: bool = True,
        **kwargs,
    ) -> GDriveItem:
        """Create a binary file in a folder, including an empty file.

        Multipart uploads handle small files; larger files stream through a
        resumable Drive session. ``content`` can be a Path to avoid loading a
        published artifact into memory.
        """
        file_metadata = {"name": name, "parents": [parent_id], **(metadata or {})}
        response = self._upload_content(
            content,
            mime_type or "application/octet-stream",
            file_metadata,
            supports_all_drives=supports_all_drives,
        )
        return GDriveItem._from_api_response(GDriveApiFile(**response), self)

    def _binary_etag(self, expected: SourceObservation) -> str:
        item, tag = self.get_file_with_etag(expected.id)
        if not tag or not re.fullmatch(r'"[!#-~]+"', tag):
            raise ValueError("Conditional Drive update requires a strong ETag")
        if not expected.same_revision(
            _observe_file(self, expected.id, item, expected.root_id)
        ):
            raise GoogleDriveError("Drive file changed before update", status_code=412)
        return tag

    def rename_binary_if_match(
        self, expected: SourceObservation, name: str
    ) -> SourceObservation:
        """Rename one verified binary by ID. Never replay a lost PATCH.

        Require a strong ETag and verify ancestry, name and checksum afterward.
        Drive allows duplicate names. Callers own naming policy.
        """
        if (
            not name.strip()
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or expected.trashed
            or not expected.version
            or not expected.checksum
            or expected.mime_type.startswith("application/vnd.google-apps.")
        ):
            raise ValueError("Expected a versioned binary and a single filename")
        tag = self._binary_etag(expected)
        if expected.name == name:
            return expected
        try:
            self._request(
                "PATCH",
                f"{DRIVE_URL}/files/{expected.id}",
                params={"supportsAllDrives": "true", "fields": "id"},
                headers={"If-Match": tag},
                json={"name": name},
                allow_redirects=False,
            )
        except GoogleDriveError as exc:
            if not _ambiguous_write(exc):
                raise
        try:
            actual = observe_drive(self, expected.id, root_id=expected.root_id)
        except (GoogleDriveError, ValueError) as exc:
            raise DriveEffectUnconfirmed("Cannot verify Drive rename") from exc
        path = expected.relative_path
        if (
            actual.trashed
            or not actual.version
            or actual.name != name
            or actual.mime_type != expected.mime_type
            or actual.checksum != expected.checksum
            or actual.parent_ids != expected.parent_ids
            or (
                path and actual.relative_path != path.removesuffix(expected.name) + name
            )
        ):
            raise DriveEffectUnconfirmed("Drive file differs after rename")
        return actual

    def replace_binary_if_match(
        self, expected: SourceObservation, content: bytes
    ) -> SourceObservation:
        """Return the verified observation after checking or replacing a small binary.

        Use only where stale If-Match rejection has been tested for media uploads.
        Never fall back to an unconditional upload. Reconcile ambiguous writes
        by ID, location, checksum and downloaded bytes without replaying them.
        """
        if (
            not isinstance(content, bytes)
            or not 0 < len(content) <= self._multipart_limit
            or expected.trashed
            or not expected.version
            or not expected.checksum
            or expected.mime_type.startswith("application/vnd.google-apps.")
        ):
            raise ValueError(
                "Expected a versioned Drive binary and 1 byte to 5 MiB of data"
            )
        digest = sha256(content).hexdigest()
        key = expected.id
        if digest != expected.checksum:
            tag = self._binary_etag(expected)
            try:
                self._request(
                    "PATCH",
                    f"{UPLOAD_URL}/{key}",
                    params={"supportsAllDrives": "true", "uploadType": "media"},
                    headers={"If-Match": tag, "Content-Type": expected.mime_type},
                    data=content,
                    allow_redirects=False,
                )
            except GoogleDriveError as exc:
                if not _ambiguous_write(exc):
                    raise
        try:
            data = self.download_file(key)
            actual = observe_drive(self, key, root_id=expected.root_id)
        except (GoogleDriveError, ValueError) as exc:
            raise DriveEffectUnconfirmed("Cannot verify the Drive replacement") from exc
        if (
            actual.trashed
            or actual.name != expected.name
            or actual.parent_ids != expected.parent_ids
            or actual.relative_path != expected.relative_path
            or actual.mime_type != expected.mime_type
            or not actual.version
            or actual.checksum != digest
            or data != content
        ):
            raise DriveEffectUnconfirmed(
                "Drive location or content differs after replacement"
            )
        return actual

    def update_file(
        self,
        id: str,
        params: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        file_in_bytes_or_path: str | Path | bytes | None = None,
        mime_type: Optional[str] = None,
        **kwargs,
    ) -> GDriveItem:
        """Replace content by file ID, or patch metadata/move without content."""
        if file_in_bytes_or_path is None:
            if not metadata and not params:
                raise ValueError("Provide content, metadata, or update parameters")
            response = self._request(
                "PATCH",
                f"{DRIVE_URL}/files/{id}",
                json=metadata or {},
                params={
                    "supportsAllDrives": "true",
                    "fields": ",".join(self.file_fields),
                    **(params or {}),
                },
            ).json()
        else:
            content = (
                Path(file_in_bytes_or_path)
                if isinstance(file_in_bytes_or_path, str)
                else file_in_bytes_or_path
            )
            response = self._upload_content(
                content,
                mime_type or "application/octet-stream",
                metadata,
                file_id=id,
                params=params,
            )
        return GDriveItem._from_api_response(GDriveApiFile(**response), self)

    def _upload_content(
        self,
        content: bytes | Path,
        mime_type: str,
        metadata: dict[str, Any] | None,
        *,
        file_id: str | None = None,
        params: dict[str, Any] | None = None,
        supports_all_drives: bool = True,
    ) -> dict[str, Any]:
        size = len(content) if isinstance(content, bytes) else content.stat().st_size
        method = "PATCH" if file_id else "POST"
        url = f"{UPLOAD_URL}/{file_id}" if file_id else UPLOAD_URL
        query = {
            "supportsAllDrives": str(supports_all_drives).lower(),
            "fields": ",".join(self.file_fields),
            **(params or {}),
        }

        if size > self._multipart_limit:
            return self._upload_resumable(
                method, url, content, size, mime_type, metadata, query
            )

        media = content if isinstance(content, bytes) else content.read_bytes()
        if metadata is None:
            response = self._request(
                method,
                url,
                data=media,
                headers={"Content-Type": mime_type},
                params={**query, "uploadType": "media"},
            )
        else:
            boundary = f"fileroute-{uuid4().hex}"
            body = (
                (
                    f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                    f"{json.dumps(metadata)}\r\n--{boundary}\r\n"
                    f"Content-Type: {mime_type}\r\n\r\n"
                ).encode("utf-8")
                + media
                + f"\r\n--{boundary}--\r\n".encode("utf-8")
            )
            response = self._request(
                method,
                url,
                data=body,
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                params={**query, "uploadType": "multipart"},
            )
        return response.json()

    @staticmethod
    def _retryable_upload_error(exc: GoogleApiError) -> bool:
        if exc.status_code is None or is_transient_status(exc.status_code):
            return True
        if exc.status_code != HTTPStatus.FORBIDDEN:
            return False
        error = (exc.response_json or {}).get("error")
        if not isinstance(error, dict):
            return False
        reasons = [
            entry.get("reason")
            for entry in error.get("errors", [])
            if isinstance(entry, dict)
        ]
        return any(
            reason in {"rateLimitExceeded", "userRateLimitExceeded"}
            for reason in reasons
        )

    def _upload_resumable(
        self,
        method: str,
        url: str,
        content: bytes | Path,
        size: int,
        mime_type: str,
        metadata: dict[str, Any] | None,
        query: dict[str, Any],
    ) -> dict[str, Any]:
        """Stream chunks through Drive's upload session; probe after lost replies.

        Drive's 308 Range reports the last stored byte. A retry seeks to that
        offset rather than blindly resending a possibly completed create.
        See https://developers.google.com/workspace/drive/api/guides/manage-uploads.
        """
        initiation = self._request(
            method,
            url,
            json=metadata or {},
            params={**query, "uploadType": "resumable"},
            headers={
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(size),
                "Content-Type": "application/json; charset=UTF-8",
            },
        )
        session_url = initiation.headers.get("Location", "")
        parsed_session = urlparse(session_url)
        if (
            parsed_session.scheme != "https"
            or parsed_session.hostname != "www.googleapis.com"
        ):
            raise GoogleDriveError("Drive did not return a valid resumable upload URL")

        stream = BytesIO(content) if isinstance(content, bytes) else content.open("rb")
        with stream:
            offset = 0
            failures = 0
            while offset < size:
                stream.seek(offset)
                chunk = stream.read(min(self._upload_chunk_size, size - offset))
                end = offset + len(chunk) - 1
                try:
                    response = self._request(
                        "PUT",
                        session_url,
                        data=chunk,
                        headers={
                            "Content-Type": mime_type,
                            "Content-Range": f"bytes {offset}-{end}/{size}",
                        },
                    )
                except GoogleDriveError as exc:
                    if not self._retryable_upload_error(exc):
                        raise
                    if failures >= 3:
                        raise
                    failures += 1
                    time.sleep(retry_delay(failures, headers=exc.response_headers))
                    response = self._request(
                        "PUT",
                        session_url,
                        headers={
                            "Content-Length": "0",
                            "Content-Range": f"bytes */{size}",
                        },
                    )
                if response.status_code in {200, 201}:
                    return response.json()
                if response.status_code != 308:
                    raise GoogleDriveError(
                        f"Unexpected resumable upload response: {response.status_code}"
                    )
                stored = response.headers.get("Range")
                match = re.fullmatch(r"bytes=0-(\d+)", stored or "")
                next_offset = int(match.group(1)) + 1 if match else 0
                if next_offset > size or (next_offset <= offset and failures == 0):
                    raise GoogleDriveError("Drive resumable upload made no progress")
                if next_offset > offset:
                    failures = 0
                offset = next_offset
        raise GoogleDriveError("Drive resumable upload ended without file metadata")

    def create_folder(self, parent_folder_id: str, name: str) -> GDriveItem:
        headers = {**self._hdrs, "Content-Type": "application/json; charset=UTF-8"}
        payload = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_folder_id]}
        response = self._request(
            "POST",
            f"{DRIVE_URL}/files",
            headers=headers,
            params={"supportsAllDrives": "true", "fields": ",".join(self.file_fields)},
            data=json.dumps(payload),
        )
        api_metadata = GDriveApiFile(**response.json())
        return GDriveItem._from_api_response(api_metadata=api_metadata, client=self)

    @classmethod
    def _validate_upload(
        cls, target: Location, relative: Path | None, payload: Path | None
    ) -> None:
        path = target.target_path()
        url = urlparse(path)
        if (url.query or url.fragment) and not cls.recognizes_url(path):
            raise ValueError(
                "Upload needs a direct folder/file URL without a query or fragment"
            )
        if relative is None and not target.service_id and target.entity_type != "File":
            raise ValueError(
                f"Google Drive file target {target.path!r} needs an ID; "
                "use a file URL or a folder target to create a file"
            )

    def _bind_upload(
        self, address: Location, relative: Path | None, boundaries: tuple[Location, ...]
    ) -> BoundUpload:
        return bind_tree(self.get_item, address, relative, boundaries)

    def _upload(self, target: BoundUpload, payload: Path) -> GDriveItem:
        """Publish beneath a folder ID, URL, or scoped Drive path.

        Only missing *child* folders are created. Names are not unique in
        Drive, so an ambiguous folder or file name is never chosen arbitrarily.
        See https://developers.google.com/workspace/drive/api/reference/rest/v3/files.
        """
        location, relative = target.address, target.remaining
        if relative is None:
            return self._replace_file(location, payload)
        if relative.is_absolute() or ".." in relative.parts or not relative.name:
            raise ValueError(f"Unsafe relative upload path: {relative}")
        folder = self.get_item(location)
        if not folder.is_directory:
            raise ValueError(
                f"Publication destination is not a folder: {location.path}"
            )
        parent_id = folder.id
        drive_id = folder._drive_id or location.drive_id
        for part in relative.parts[:-1]:
            matches = self.list_children(parent_id, drive_id=drive_id, name=part)
            if len(matches) > 1:
                raise ValueError(
                    f"Ambiguous Google Drive folder {part!r} under {parent_id}"
                )
            if matches:
                if matches[0].mimeType != FOLDER_MIME:
                    raise ValueError(f"Upload path is occupied by a file: {part}")
                parent_id = str(matches[0].id)
            else:
                parent_id = self.create_folder(parent_id, part).id

        matches = self.list_children(parent_id, drive_id=drive_id, name=relative.name)
        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous Google Drive file {relative.name!r} under {parent_id}; use an exact file URL"
            )
        mime_type = mimetypes.guess_type(relative.name)[0] or "application/octet-stream"
        if matches:
            match = matches[0]
            self._require_binary_file(match.mimeType, match.name or relative.name)
            return self.update_file(
                str(match.id), file_in_bytes_or_path=payload, mime_type=mime_type
            )
        return self.create_file(relative.name, parent_id, payload, mime_type=mime_type)

    def _replace_file(
        self, location: Location, local_file_path: str | Path
    ) -> GDriveItem:
        """Replace the content of an exact file target by its stable Drive ID."""
        item = self.get_item(location)
        self._require_binary_file(item.mime_type, item.name)
        mime_type = mimetypes.guess_type(item.name)[0] or "application/octet-stream"
        return self.update_file(
            item.id, file_in_bytes_or_path=Path(local_file_path), mime_type=mime_type
        )

    @staticmethod
    def _require_binary_file(mime_type: str | None, name: str) -> None:
        if mime_type == FOLDER_MIME or (mime_type or "").startswith(
            "application/vnd.google-apps."
        ):
            raise ValueError(
                f"Cannot replace Google Workspace file, shortcut, or folder {name!r} with binary content"
            )

    def get_by_url(self, url: str) -> GDriveItem:
        """Resolve a Google Drive file or folder URL."""
        return self.get_from_id(self._extract_id_from_url(str(url)))

    @classmethod
    def recognizes_url(cls, url: str) -> bool:
        parsed = urlparse(url)
        return parsed.scheme in {"http", "https"} and (
            parsed.hostname or ""
        ).lower() in {"drive.google.com", "docs.google.com"}

    @classmethod
    def parse_location(
        cls, location: Location, *, source: bool = False
    ) -> ResolvedLocation:
        if source and location.service_id is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", location.service_id):
                raise ValueError(
                    f"Invalid Google Drive serviceId: {location.service_id!r}"
                )
            return ResolvedLocation(
                ServiceType.GOOGLE_DRIVE, service_id=location.service_id
            )
        path = location.target_path()
        parsed = urlparse(path)
        context = {
            key: value
            for key in ("drive", "drive_id", "root_id")
            if (value := getattr(location, key)) is not None
        }
        if cls.recognizes_url(path):
            folder = "/folders/" in parsed.path
            if folder and location.entity_type == "File":
                raise ValueError(
                    f"Google Drive folder URL cannot be a file target: {path}"
                )
            if (
                not folder
                and location.entity_type in {"Directory", "Container"}
                and "/d/" in parsed.path
            ):
                raise ValueError("Google Drive file URL cannot be a folder target")
            item_id = (
                cls._extract_source_id(path)
                if source
                else cls._extract_id_from_url(path)
            )
            return ResolvedLocation(
                ServiceType.GOOGLE_DRIVE,
                service_id=item_id,
                entity_type="Directory"
                if folder and not location.entity_type
                else None,
                context=context,
            )
        if parsed.scheme:
            if parsed.scheme not in {"http", "https"}:
                raise ValueError(
                    f"Google Drive requires a URL or scoped path: {location.path}"
                )
            return ResolvedLocation(ServiceType.GOOGLE_DRIVE, context=context)
        if not (
            location.drive
            or location.drive_id
            or location.root_id
            or location.service_id
        ):
            raise ValueError(
                f"Google Drive path requires drive, driveId, or rootId: {path!r}"
            )
        return ResolvedLocation(
            ServiceType.GOOGLE_DRIVE, relative_path(path), context=context
        )

    def get_item(self, location: Location) -> GDriveItem:
        if location.locate_by is not None or location.uri is not None:
            address = source_address(location)
            if address is None or address.service_type != ServiceType.GOOGLE_DRIVE:
                raise ValueError("Expected a Google Drive source")
            location = address
        if location.service_id:
            return self.get_from_id(location.service_id)
        if location.root_id or location.drive_id or location.drive:
            path = location.remote_path
            if path is None:
                path = relative_path(location.target_path())
            return self._get_from_scoped_path(location, path)
        return self.get_by_url(location.target_path())

    def _get_from_scoped_path(self, location: Location, path: str) -> GDriveItem:
        if location.root_id:
            root = self.get_from_id(location.root_id)
            if root.id != location.root_id or not root.is_directory:
                raise ValueError(
                    f"Google Drive rootId must identify a folder: {location.root_id!r}"
                )
            root._container_id = root.id
            root._path = ""
            return cast(GDriveItem, root.get_path(path))
        if location.drive_id:
            root = GDriveItem(
                client=self,
                path="",
                id=location.drive_id,
                name=location.drive or "",
                mime_type=FOLDER_MIME,
                kind="drive",
                drive_id=location.drive_id,
                container_id=location.drive_id,
            )
            return cast(GDriveItem, root.get_path(path))
        assert location.drive is not None
        return self.get_from_path(location.drive, path)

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
        item = self.get_item(location)
        context = {
            key: value
            for key in ("drive", "drive_id")
            if (value := getattr(location, key)) is not None
        }
        if item._drive_id:
            context["drive_id"] = item._drive_id
        return ResolvedLocation(
            ServiceType.GOOGLE_DRIVE,
            location.remote_path,
            item.id,
            "Directory" if item.is_directory else "File",
            context,
        )

    def get_from_id(self, file_id: str) -> GDriveItem:
        """Resolve a Google Drive item ID."""
        metadata = self.get_file(file_id)
        parents = metadata.parents or [None]
        if len(parents) > 1:
            raise ValueError(
                f"Item {metadata.name} has multiple parents, which is not "
                "supported by GDriveItem model"
            )
        return GDriveItem._from_api_response(api_metadata=metadata, client=self)

    def get_from_path(self, drive_name: str, path: str = "") -> GDriveItem:
        """Resolve a path relative to a My Drive or Shared Drive root."""
        normalized_drive_name = drive_name.lower().replace(" ", "").strip()

        if normalized_drive_name == "mydrive":
            metadata = self.get_file("root")
            root = GDriveItem._from_api_response(
                metadata, self, path="", container_id=metadata.id
            )
        elif normalized_drive_name == "sharedwithme":
            raise ValueError(
                "'Shared with me' has no stable hierarchy root; resolve an item by URL"
            )
        else:
            matches = [
                drive
                for drive in self.list_drives()
                if (drive.name or "").lower().replace(" ", "").strip()
                == normalized_drive_name
            ]
            if not matches:
                raise FileNotFoundError(f"Drive '{drive_name}' not found")
            if len(matches) > 1:
                raise ValueError(f"Drive name '{drive_name}' is ambiguous")
            drive = matches[0]
            root = GDriveItem(
                client=self,
                path="",
                id=drive.id,
                name=drive.name,
                mime_type=FOLDER_MIME,
                kind="drive",
                container_id=drive.id,
                drive_id=drive.id,
            )

        return cast(GDriveItem, root.get_path(path))

    @staticmethod
    def _extract_source_id(url: str, *, file_only: bool = False) -> str:
        parsed = urlparse(url)
        route = r"(?:file|document|spreadsheets|presentation)/(?:u/[0-9]+/)?d"
        if not file_only:
            route += r"|(?:drive/)?(?:u/[0-9]+/)?folders"
        match = re.match(
            rf"^/(?:u/[0-9]+/)?(?:{route})/([A-Za-z0-9_-]+)(?:/|$)", parsed.path
        )
        if match:
            return match[1]
        query_route = "open" if file_only else "(?:open|uc)"
        if re.fullmatch(rf"/(?:u/[0-9]+/)?{query_route}/?", parsed.path):
            ids = parse_qs(parsed.query, keep_blank_values=True).get("id", [])
            if len(ids) == 1 and re.fullmatch(r"[A-Za-z0-9_-]+", ids[0]):
                return ids[0]
        kind = "file" if file_only else "file or folder"
        raise ValueError(f"Expected an ID-bearing Google Drive {kind} URI: {url!r}")

    @staticmethod
    def _extract_id_from_url(url: str) -> str:
        patterns = [
            r"/document/d/([a-zA-Z0-9_-]+)",
            r"/spreadsheets/d/([a-zA-Z0-9_-]+)",
            r"/presentation/d/([a-zA-Z0-9_-]+)",
            r"/file/d/([a-zA-Z0-9_-]+)",
            r"/folders/([a-zA-Z0-9_-]+)",
            r"(?:\?|&)id=([a-zA-Z0-9_-]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        raise ValueError(f"Could not extract Google Drive ID from URL: {url}")


class _UnverifiedLineage(ValueError):
    """Folder metadata cannot prove a path relative to the requested root."""


def _path_below(
    item: GDriveApiFile, root_id: str, get_file: Callable[[str], GDriveApiFile]
) -> tuple[str | None, bool]:
    """Return the path to an item only when its folder lineage reaches root."""
    current = item
    seen: set[str | None] = set()
    parts: list[str] = []
    trashed = bool(item.trashed)
    while not trashed:
        if current.id in seen:
            raise _UnverifiedLineage("Repeated ancestor in Drive lineage")
        seen.add(current.id)
        if current.id == root_id:
            if current.mimeType != FOLDER_MIME:
                raise _UnverifiedLineage("Drive root must be a folder")
            return "/".join(reversed(parts)), False
        if (
            not current.name
            or current.name in {".", ".."}
            or "/" in current.name
            or "\\" in current.name
        ):
            raise _UnverifiedLineage(
                "Drive name cannot be represented in a template path"
            )
        parts.append(current.name)
        if not current.parents:
            break
        if len(current.parents) != 1:
            raise _UnverifiedLineage("Ambiguous Drive lineage")
        parent = current.parents[0]
        current = get_file(parent)
        if (
            current.id != parent
            or current.mimeType != FOLDER_MIME
            or current.trashed is None
        ):
            raise _UnverifiedLineage("Incomplete Drive folder lineage")
        trashed = current.trashed
    return None, trashed


class GDriveItem(ServiceItem):
    """A Google Drive file or folder item backed by the Drive REST API.

    Whether an instance represents a file or a directory is determined at
    runtime by :attr:`is_directory` (based on ``mimeType``).


    TODO: have capability of event driven workflows: https://developers.google.com/workspace/events/guides/events-drive


    API Resource References
    -------
    https://developers.google.com/workspace/drive/api/reference/rest/v3/files#File
    """

    def __init__(
        self,
        client: GoogleDriveClient | None = None,
        path: str = "",
        id: str | None = None,
        name: str | None = None,
        source_url: str | None = None,
        parent_id: str | None = None,
        mime_type: str | None = None,
        kind: Optional[str] = None,
        container_id: str | None = None,
        drive_id: str | None = None,
        trashed: bool | None = None,
        version: str | None = None,
        modifiedTime: str | None = None,
        md5Checksum: str | None = None,
        sha256Checksum: str | None = None,
        appProperties: dict[str, str] | None = None,
    ):
        self.kind = kind
        self._client = client
        self._path = path
        self._container_id = container_id
        self._drive_id = drive_id
        self._file = GDriveApiFile(
            id=id,
            name=name,
            mimeType=mime_type,
            webViewLink=source_url,
            parents=[parent_id] if parent_id else [],
            trashed=trashed,
            version=version,
            modifiedTime=modifiedTime,
            md5Checksum=md5Checksum,
            sha256Checksum=sha256Checksum,
            appProperties=appProperties or {},
        )

    @property
    def observed_metadata(self) -> dict[str, Any]:
        """Return listed Drive facts, omitting unavailable optional fields."""
        return {
            "name": self.name,
            "mimeType": self.mime_type,
            "parents": list(self._file.parents),
            **self._file.model_dump(
                include={
                    "version",
                    "modifiedTime",
                    "md5Checksum",
                    "sha256Checksum",
                    "appProperties",
                },
                exclude_defaults=True,
            ),
        }

    @property
    def version(self) -> str | None:
        """Last observed provider version; never a downloaded-content checksum."""
        return self._file.version

    @classmethod
    def _from_api_response(
        cls,
        api_metadata: GDriveApiFile | GDriveApiDrive,
        client: "GoogleDriveClient",
        *,
        path: str | None = None,
        container_id: str | None = None,
        drive_id: str | None = None,
    ) -> "GDriveItem":
        kind = api_metadata.kind
        if isinstance(api_metadata, GDriveApiDrive):
            api_metadata = GDriveApiFile(
                id=api_metadata.id, name=api_metadata.name, mimeType=FOLDER_MIME
            )
        if len(api_metadata.parents) > 1:
            raise ValueError(
                "GDriveItem model only supports single parent; found multiple"
            )
        if drive_id and api_metadata.driveId and drive_id != api_metadata.driveId:
            raise ValueError(
                f"Conflicting Google Drive IDs: {drive_id!r} and {api_metadata.driveId!r}"
            )
        item = cls(
            client=client,
            kind=kind,
            path=path if path is not None else api_metadata.name or "",
            container_id=container_id,
            drive_id=api_metadata.driveId or drive_id,
        )
        item._file = api_metadata.model_copy(deep=True)
        return item

    @property
    def client(self) -> "GoogleDriveClient":
        if self._client is None:
            raise ValueError("Cannot access client: it was not provided.")
        return self._client

    @property
    def _parent_id(self) -> str | None:
        return self._file.parents[0] if self._file.parents else None

    @property
    def mime_type(self) -> str | None:
        return self._file.mimeType

    @property
    def children(self) -> list["ServiceItem"]:
        """Direct children of this directory; empty list for files."""
        if not self.is_directory:
            return []
        indexed = self._indexed_children()
        if indexed is not None:
            return indexed

        children = self.client.list_children(self.id, drive_id=self._drive_id)
        for child in children:
            if (
                not child.id
                or not child.name
                or not child.mimeType
                or child.parents != [self.id]
            ):
                raise GoogleDriveError(
                    f"Invalid Google Drive child metadata under {self.id!r}"
                )
        child_items = [
            GDriveItem._from_api_response(
                api_metadata=child,
                client=self.client,
                path=self._child_path(child.name or "Untitled"),
                container_id=self._container_id,
                drive_id=self._drive_id,
            )
            for child in children
        ]
        return self._cache_children(child_items)

    @property
    def drive_id(self) -> str | None:
        return self._drive_id

    def check_discovery_root(self) -> None:
        if self._file.trashed:
            raise ValueError(f"Google Drive root {self.id!r} is trashed")
        if self.kind == "drive":
            metadata = self.client.get_file(self.id)
            if (
                metadata.id != self.id
                or metadata.mimeType != FOLDER_MIME
                or metadata.trashed
                or (metadata.driveId and metadata.driveId != self.drive_id)
            ):
                raise ValueError(f"Invalid Google Drive root metadata for {self.id!r}")

    def _ancestor(self, parent_id: str) -> GDriveItem:
        return self.client.get_from_id(parent_id)

    def include_child(self, child: ServiceItem) -> bool:
        if not isinstance(child, GDriveItem):
            raise ValueError("Unexpected child provider")
        return (
            child.mime_type != GoogleMimeTypes.SHORT.value and not child._file.trashed
        )

    def _child_path(self, name: str) -> str:
        return f"{self.path.rstrip('/')}/{name}".strip("/")

    def _resolve_children(self, name: str) -> list["ServiceItem"]:
        indexed = self._indexed_children()
        if indexed is not None:
            return [child for child in indexed if child.name == name]
        metadata = self.client.resolve_descendant(
            parent_id=self.id, name=name, drive_id=self._drive_id
        )
        return [
            GDriveItem._from_api_response(
                entry,
                self.client,
                path=self._child_path(entry.name or "Untitled"),
                container_id=self._container_id,
                drive_id=self._drive_id,
            )
            for entry in metadata
        ]

    def _scan_descendants(self) -> list["ServiceItem"]:
        metadata = self.client.scan_descendants(drive_id=self._drive_id)
        by_parent: dict[str, list[GDriveApiFile]] = {}
        for entry in metadata:
            if len(entry.parents) > 1:
                raise ValueError(f"Google Drive item {entry.id!r} has multiple parents")
            if entry.parents:
                by_parent.setdefault(entry.parents[0], []).append(entry)

        descendants: list[ServiceItem] = []
        pending: list[tuple[GDriveItem, GDriveApiFile]] = [
            (self, child) for child in by_parent.get(str(self.id), [])
        ]
        while pending:
            parent, entry = pending.pop(0)
            item = GDriveItem._from_api_response(
                entry,
                self.client,
                path=parent._child_path(entry.name or "Untitled"),
                container_id=self._container_id,
                drive_id=self._drive_id,
            )
            descendants.append(item)
            pending.extend((item, child) for child in by_parent.get(str(item.id), []))
        return descendants

    @property
    def id(self) -> str:
        if self._file.id is None:
            raise ValueError("Cannot access ID of an item that has no ID")
        return self._file.id

    @property
    def name(self) -> str:
        return self._file.name or "Untitled"

    @property
    def path(self) -> str:
        return self._path

    @property
    def source_url(self) -> str:
        return self._file.webViewLink or ""

    def source_metadata(self, source: Location | None = None) -> ResolvedLocation:
        context = {"drive_id": self._drive_id} if self._drive_id else {}
        root_id = source.root_id if source is not None else None
        path = None
        if self._container_id and root_id in (None, self._container_id):
            root_id = self._container_id
            path = self.path
        elif source is not None and (root_id or self._drive_id):
            root_id = root_id or self._drive_id
            assert root_id is not None
            try:
                path, _ = _path_below(self._file, root_id, self.client.get_file)
            except (FileNotFoundError, _UnverifiedLineage):
                pass
            except GoogleDriveError as exc:
                details = (exc.response_json or {}).get("error") or {}
                reasons = {error.get("reason") for error in details.get("errors", [])}
                if exc.status_code != HTTPStatus.NOT_FOUND and not (
                    exc.status_code == HTTPStatus.FORBIDDEN
                    and reasons <= {"forbidden", "insufficientFilePermissions"}
                ):
                    raise
        if root_id:
            context["root_id"] = root_id
        uri = self.source_url or None
        try:
            if (
                uri is None
                or not GoogleDriveClient.recognizes_url(uri)
                or GoogleDriveClient._extract_source_id(uri) != self.id
            ):
                uri = None
        except ValueError:
            uri = None
        if uri is None:
            if self.is_directory:
                uri = f"https://drive.google.com/drive/folders/{self.id}"
            else:
                uri = f"https://drive.google.com/file/d/{self.id}/view"
        return ResolvedLocation(
            self.service_type,
            path or None,
            self.id,
            "Directory" if self.is_directory else "File",
            context,
            uri,
        )

    @property
    def is_directory(self) -> bool:
        return self.mime_type == FOLDER_MIME

    @property
    def service_type(self) -> ServiceType:
        return ServiceType.GOOGLE_DRIVE

    def refresh(self, *, include_children: bool = True) -> "GDriveItem":
        """Re-fetch raw metadata (and optionally children) from the API."""
        if self.id is None:
            raise ValueError("Cannot refresh an item with no ID")
        refreshed = self.client.get_file(
            self.id, fields=",".join(GDriveApiFile.model_fields)
        )
        if refreshed.id != self.id or len(refreshed.parents) > 1:
            raise ValueError("Invalid Drive identity or parents on refresh")
        old_name = self.name
        old_path = Path(self.path)
        self._invalidate_traversal()
        self._file = refreshed.model_copy(deep=True)
        if self.path and old_path.name == old_name:
            self._path = str(old_path.with_name(self.name)).replace("\\", "/")
        return self

    def export(
        self, target_mime_type: Optional[str] = None, output_path: Optional[str] = None
    ) -> Union[bytes, str]:
        """Export this item if it's a Google Workspace file, otherwise download it.

        Google Workspace files are exported to their default format or to
        *target_mime_type* if provided.  Non-Google files are downloaded as-is.
        """
        if not self.client._is_google_workspace_file(self.mime_type or ""):
            if output_path:
                self.download(target=output_path)
                return output_path
            return self.client.download_file(self.id)

        return self.client.export_file(
            file_id=self.id, mime_type=target_mime_type, output_path=output_path
        )

    def download(self, target: str | Path) -> None:
        """Download this item.

        Directories are walked recursively via :meth:`iter_files` and each
        leaf file is written relative to *target*.  Files are written
        directly; Google Workspace files are exported to their default format.
        """
        if self.is_directory:
            super().download(target)
            return
        target_path = Path(target)
        if target_path.is_dir():
            target_path = target_path / self.name

        target_path.parent.mkdir(parents=True, exist_ok=True)
        content = self.client.download_file(self.id)
        if isinstance(content, (bytes, bytearray, memoryview)):
            with open(target_path, "wb") as f:
                f.write(content)
        else:
            with open(target_path, "w", encoding="utf-8") as f:
                f.write(str(content))

    def move(self, new_parent_id: str) -> "ServiceItem":
        """Move this item to a new parent directory."""
        index = getattr(self, "_traversal_index", None)
        new_parent = (
            index.items_by_id.get(str(new_parent_id)) if index is not None else None
        )
        # Update the parent reference in the API
        params = {"addParents": new_parent_id}

        if self.parent_id:
            params["removeParents"] = self.parent_id

        self.client.update_file(self.id, params=params)
        self._invalidate_traversal()
        self._file.parents = [new_parent_id]
        if new_parent is not None:
            self._path = f"{new_parent.path.rstrip('/')}/{self.name}".strip("/")
        return self

    def add_comment(self, body: str) -> "ServiceItem":
        """Post a comment on this file via the Drive v3 comments API."""
        url = f"{DRIVE_URL}/files/{self.id}/comments"
        headers = {**self.client._hdrs, "Content-Type": "application/json"}
        self.client._request(
            "POST",
            url,
            headers=headers,
            params={"fields": "id"},
            json={"content": body},
        )
        return self


class SourceObservation(BaseModel):
    """Exact item facts. relative_path is populated only with verified root ancestry."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(min_length=1)
    url: str
    mime_type: str
    name: str
    parent_ids: tuple[str, ...]
    version: str | None
    trashed: bool
    properties: dict[str, str]
    root_id: str | None = None
    relative_path: str | None = None
    checksum: str | None = None
    revision_id: str | None = None

    def same_revision(self, other: SourceObservation) -> bool:
        """Compare provider identity, content and location facts independent of presentation URLs."""
        return self.model_dump(exclude={"url"}) == other.model_dump(exclude={"url"})

    @classmethod
    def _from_file(
        cls,
        item: GDriveApiFile,
        *,
        root_id: str | None,
        relative_path: str | None,
        trashed: bool,
    ) -> SourceObservation:
        if not item.id or not item.mimeType:
            raise GoogleDriveError("Missing Drive file ID or MIME type")
        return cls(
            id=item.id,
            url=item.webViewLink or f"https://drive.google.com/file/d/{item.id}/view",
            mime_type=item.mimeType,
            name=item.name or "",
            parent_ids=tuple(item.parents),
            version=item.version,
            trashed=trashed,
            properties=item.appProperties,
            checksum=item.sha256Checksum,
            revision_id=item.headRevisionId,
            root_id=root_id,
            relative_path=relative_path,
        )


def observe_drive(
    client: GoogleDriveClient, file_id: str, *, root_id: str | None = None
) -> SourceObservation:
    """Inspect exact ID and, optionally, its current path below root. 404 remains ambiguous."""
    return _observe_file(client, file_id, client.get_file(file_id), root_id)


def _observe_file(
    client: GoogleDriveClient, file_id: str, item: GDriveApiFile, root_id: str | None
) -> SourceObservation:
    if item.id != file_id or not item.mimeType or item.trashed is None:
        raise ValueError(f"Incomplete Drive metadata for {file_id}")
    relative, trashed = (
        _path_below(item, root_id, client.get_file) if root_id else (None, item.trashed)
    )
    return SourceObservation._from_file(
        item, root_id=root_id, relative_path=relative, trashed=trashed
    )


class DriveEffectUnconfirmed(WriteUnconfirmed):
    """The provider could not confirm the requested effect by exact identity."""


def ensure_reserved_binary(
    client: GoogleDriveClient,
    file_id: str,
    *,
    parent: str,
    name: str,
    source: bytes | Path,
    mime_type: str,
    properties: dict[str, str],
    retain_revision_sha256: str | None = None,
) -> SourceObservation:
    """Create or recover one binary by reserved ID without replaying an uncertain write.

    With a retention digest, verify the intended destination and content before
    retaining the head revision. Read that revision once and recheck its binding.
    """
    if mime_type.startswith("application/vnd.google-apps."):
        raise ValueError("Reserved ID creation requires a binary MIME type")
    if retain_revision_sha256 is not None:
        if isinstance(source, Path):
            source = source.read_bytes()
        if sha256(source).hexdigest() != retain_revision_sha256:
            raise ValueError("The source differs from the expected retention digest")
    try:
        file = observe_drive(client, file_id)
    except GoogleDriveError as exc:
        if exc.status_code != 404:
            raise
        try:
            client.create_file(
                name,
                parent,
                source,
                mime_type=mime_type,
                metadata={"id": file_id, "appProperties": properties},
            )
        except GoogleDriveError as write_error:
            if write_error.status_code != HTTPStatus.CONFLICT and not _ambiguous_write(
                write_error
            ):
                raise
        try:
            file = observe_drive(client, file_id)
        except (GoogleDriveError, ValueError) as read_error:
            raise DriveEffectUnconfirmed(
                "Could not verify the reserved Drive file"
            ) from read_error
    if file.trashed or file.mime_type != mime_type or file.properties != properties:
        raise ValueError("Reserved Drive file differs from its expected binding")
    if retain_revision_sha256 is None:
        return file
    if (
        file.parent_ids != (parent,)
        or file.name != name
        or not file.version
        or not file.revision_id
        or file.checksum != retain_revision_sha256
    ):
        raise ValueError("Reserved Drive destination or content differs")
    try:
        data = client.read_binary_revision(file_id, file.revision_id, retain=True)
        current = observe_drive(client, file_id)
    except (GoogleDriveError, ValueError) as exc:
        raise DriveEffectUnconfirmed(
            "Could not verify retained Drive revision"
        ) from exc
    # Retention can change metadata. Require the same binary revision and binding.
    if (
        data != source
        or not current.version
        or not file.model_copy(update={"version": current.version}).same_revision(
            current
        )
    ):
        raise DriveEffectUnconfirmed(
            "Drive content or binding changed during retention"
        )
    return current


class MoveResult(BaseModel):
    outcome: Literal["completed", "stale", "unsupported", "unconfirmed"]
    observation: SourceObservation | None = None


def checked_move(
    client: GoogleDriveClient,
    expected: SourceObservation,
    destination: str,
    *,
    conditional_supported: bool = False,
) -> MoveResult:
    """Move only with operator-verified conditional support, then read back the exact ID."""
    if not conditional_supported:
        return MoveResult(outcome="unsupported")
    current, etag = client.get_file_with_etag(expected.id)
    if not etag:
        return MoveResult(outcome="unsupported")
    if (
        not expected.version
        or expected.trashed
        or (expected.root_id and not expected.relative_path)
        or current.id != expected.id
        or current.version != expected.version
        or len(expected.parent_ids) != 1
        or not expected.same_revision(
            _observe_file(client, expected.id, current, expected.root_id)
        )
    ):
        return MoveResult(outcome="stale")
    try:
        client.move_if_match(expected.id, expected.parent_ids[0], destination, etag)
    except GoogleDriveError as exc:
        if exc.status_code == 412:
            return MoveResult(outcome="stale")
    try:
        actual = observe_drive(client, expected.id, root_id=expected.root_id)
    except (GoogleDriveError, ValueError):
        return MoveResult(outcome="unconfirmed")
    if (
        actual.parent_ids == (destination,)
        and not actual.trashed
        and (not expected.root_id or actual.relative_path)
    ):
        return MoveResult(outcome="completed", observation=actual)
    return MoveResult(outcome="unconfirmed")


__all__ = [
    "GoogleMimeTypes",
    "GoogleDriveClient",
    "GDriveItem",
    "SourceObservation",
    "DriveEffectUnconfirmed",
    "MoveResult",
    "observe_drive",
    "ensure_reserved_binary",
    "checked_move",
]
