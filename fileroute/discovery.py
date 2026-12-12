"""Match remote file metadata and build concrete input catalogs."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path, PureWindowsPath
import re
from typing import Any, Iterator, Literal
from urllib.parse import parse_qsl, urlsplit

from botocore.exceptions import BotoCoreError, ClientError
from parse import Parser
from pydantic import BaseModel, ConfigDict, Field

from fileroute.clients.base import BaseClient
from fileroute.clients.googledrive import FOLDER_MIME, GDriveItem, GoogleMimeTypes
from fileroute.clients.s3 import S3Item
from fileroute.clients.sharepoint import SharepointItem
from fileroute.descriptor import _local_artifact_path, find, load, local_path, walk
from fileroute.exceptions import GoogleRefreshError, RemoteApiError
from fileroute.item import FileMatch, ServiceItem, _registered_name
from fileroute.models import (
    Catalog,
    Location,
    Resource,
    ServiceType,
    _DiscoveryMetadata,
)
from fileroute.resolution import (
    ResolvedLocation,
    _compile_template,
    _normalized_path,
    lookup_item,
    refresh_source,
    source_address,
)
from fileroute.transfer import _location_clients


def _compile_source_template(template: str) -> Parser:
    normalized = _normalized_path(template)
    if (
        not normalized.strip()
        or normalized.startswith("/")
        or PureWindowsPath(normalized).drive
        or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", normalized)
        or "://" in normalized
        or ".." in normalized.split("/")
    ):
        raise ValueError(f"Expected a relative resourcePathTemplate, got {template!r}")
    return _compile_template(normalized)


def match_source_path(location: Location, relative_path: str) -> dict[str, Any] | None:
    """Apply the catalog source template to an exact ID's verified root-relative path."""
    template = location.resource_path_template
    if not template:
        raise ValueError("Expected a source resourcePathTemplate")
    template = _normalized_path(template)
    if location.match_path_segments and relative_path.count("/") != template.count("/"):
        return None
    match = _compile_source_template(template).parse(relative_path)
    return match.named if match is not None else None


def _iter_file_matches(
    root: ServiceItem, parser: Parser, segments: tuple[Parser, ...] | None = None
) -> Iterator[FileMatch]:
    if not root.is_directory:
        raise NotADirectoryError(
            f"Discovery root is not a folder or prefix: {root.path!r}"
        )
    if isinstance(root, SharepointItem) and root._api_payload.get("remoteItem"):
        raise ValueError(
            "Declare the SharePoint shortcut's target folder as the discovery root"
        )
    if isinstance(root, GDriveItem):
        if root._trashed:
            raise ValueError(f"Google Drive root {root.id!r} is trashed")
        if root.kind == "drive":
            # Drive names and driveId paths can resolve to a synthesized root.
            metadata = root.client.get_file(root.id)
            if (
                metadata.id != root.id
                or metadata.mimeType != FOLDER_MIME
                or metadata.trashed
                or (metadata.driveId and metadata.driveId != root._drive_id)
            ):
                raise ValueError(f"Invalid Google Drive root metadata for {root.id!r}")

    seen = {root.id}
    pending = [(root, "")]
    while pending:
        item, relative = pending.pop()
        if item.is_directory:
            children = sorted(item.children, key=lambda child: (child.name, child.id))
            matched_names: set[str] = set()
            for child in reversed(children):
                if (
                    not child.id
                    or child.id in seen
                    or child.service_type != root.service_type
                    or (child.parent_id is not None and child.parent_id != item.id)
                ):
                    raise ValueError(
                        f"Invalid or repeated child {child.id!r} below {item.id!r}"
                    )
                seen.add(child.id)
                if isinstance(child, GDriveItem) and (
                    child.mime_type == GoogleMimeTypes.SHORT.value or child._trashed
                ):
                    continue
                if isinstance(child, SharepointItem) and child._api_payload.get(
                    "remoteItem"
                ):
                    continue

                name = child.name
                if (
                    not name
                    or name in {".", ".."}
                    or "/" in name
                    or "\\" in name
                    or "\0" in name
                    or PureWindowsPath(name).drive
                ):
                    raise ValueError(
                        f"Unrepresentable remote name {name!r} for {child.id!r}"
                    )
                child_path = f"{relative}/{name}" if relative else name
                if isinstance(root, S3Item):
                    prefix = f"{root.key.rstrip('/')}/" if root.key else ""
                    suffix = "/" if child.is_directory else ""
                    if (
                        not isinstance(child, S3Item)
                        or child.bucket != root.bucket
                        or child.key != f"{prefix}{child_path}{suffix}"
                    ):
                        raise ValueError(
                            f"Invalid S3 key {child.path!r} below {root.path!r}"
                        )
                if isinstance(item, SharepointItem) and isinstance(
                    child, SharepointItem
                ):
                    if item._drive_id and child._drive_id != item._drive_id:
                        raise ValueError(
                            f"Invalid SharePoint drive for child {child.id!r}"
                        )
                depth = child_path.count("/") + 1
                if segments is not None:
                    if depth > len(segments) or child.is_directory != (
                        depth < len(segments)
                    ):
                        continue
                    if segments[depth - 1].parse(name) is None:
                        continue
                    if name in matched_names:
                        raise ValueError(
                            f"Ambiguous remote path {child_path!r} under {item.id!r}"
                        )
                    matched_names.add(name)
                pending.append((child, child_path))
        else:
            match = parser.parse(relative)
            if match is not None:
                yield FileMatch(item, relative, match.named)


@dataclass(frozen=True)
class _DiscoverySource:
    name: str
    source_key: str
    local: Path
    location: Location
    address: Location
    service: ServiceType
    parser: Parser

    def matches(self, root: ServiceItem) -> Iterator[FileMatch]:
        template = self.location.resource_path_template or ""
        segments = (
            tuple(
                _compile_template(part)
                for part in _normalized_path(template).split("/")
            )
            if self.location.match_path_segments
            else None
        )
        return _iter_file_matches(root, self.parser, segments)


def _prepare_discovery(
    descriptor: Path, root: Path, selector: str | None, *, output: Path | None = None
) -> list[_DiscoverySource]:
    document = load(descriptor, resolve_references=True)
    rows = list(walk(document, include_self=True))
    if output is not None:
        resolved_output = output.resolve()
        origins = {row.origin_descriptor for row in rows} - {None}
        if any(
            resolved_output == origin or (output.exists() and output.samefile(origin))
            for origin in origins
        ):
            raise ValueError(f"Discovery output aliases an input descriptor: {output}")

    selected = find(document, selector) if selector is not None else document
    if not isinstance(selected, Catalog):
        raise ValueError("Discovery must select a catalog")
    pointer = next(row.json_pointer for row in rows if row.model is selected)

    sources = []
    targets_by_pointer: dict[str, dict[str, Location]] = {}
    for row in rows:
        entity = row.model
        if not isinstance(entity, (Catalog, Resource)):
            continue
        parent_pointer = row.json_pointer.rsplit("/", 2)[0]
        targets = entity.targets
        if targets is None:
            targets = targets_by_pointer.get(parent_pointer, {})
        targets_by_pointer[row.json_pointer] = targets
        if row.json_pointer != pointer and not row.json_pointer.startswith(
            pointer + "/"
        ):
            continue
        label = row.name_path or "root"
        if any(
            target.resource_path_template is not None for target in targets.values()
        ):
            raise ValueError(
                f"{label}: resourcePathTemplate belongs on a Catalog source"
            )
        templates = [
            (key, source)
            for key, source in (entity.sources or {}).items()
            if source.resource_path_template is not None
        ]
        if not templates:
            continue
        if not isinstance(entity, Catalog) or len(entity.sources or {}) != 1:
            raise ValueError(
                f"{label}: discovery requires a Catalog with exactly one source"
            )
        if targets:
            raise ValueError(
                f"{label}: discovery catalogs are input-only. Set targets: {{}}"
            )
        if row.effective_path is None:
            raise ValueError(f"{label}: set path for the local discovery destination")
        local = _local_artifact_path(row.effective_path, root)
        if local.exists() and not local.is_dir():
            raise NotADirectoryError(
                f"{label}: discovery destination is not a directory: {local}"
            )

        [(source_key, source)] = templates
        source = source.model_copy()
        field, locator = source.source_locator()
        try:
            assert source.resource_path_template is not None
            parser = _compile_source_template(source.resource_path_template)
            if source.entity_type not in (None, "Directory"):
                raise ValueError("A discovery source must have Directory entityType")
            address = source_address(source)
            if address is None or address.service_type is None:
                raise ValueError(
                    "Set serviceType and its namespace or use a supported source URI"
                )
            service = address.service_type
            if (
                service is ServiceType.GOOGLE_DRIVE
                and field == "uri"
                and any(
                    key.casefold() == "resourcekey"
                    for key, _ in parse_qsl(
                        urlsplit(locator).query, keep_blank_values=True
                    )
                )
            ):
                raise ValueError(
                    "Google Drive discovery requires direct access without a resource key"
                )
            if service is ServiceType.S3:
                key = address.remote_path or ""
                if address.entity_type not in {"Directory", "Container"} or (
                    key.startswith("/")
                    or "//" in key
                    or "\\" in key
                    or any(part in {".", ".."} for part in key.split("/"))
                ):
                    raise ValueError(
                        "S3 discovery root must identify an exact bucket prefix"
                    )
        except ValueError as exc:
            raise ValueError(f"{label} ({locator}): {exc}") from exc
        sources.append(
            _DiscoverySource(
                row.name_path, source_key, local, source, address, service, parser
            )
        )
    if not sources:
        raise ValueError(
            "Discovery needs at least one Catalog source with resourcePathTemplate"
        )
    return sources


def _file_source(
    match: FileMatch, root: ServiceItem, source: _DiscoverySource, profile: str | None
) -> Location:
    location = match.item._catalog_source(
        root=root, relative_path=match.relative_path, auth_profile=profile
    )
    if source.service == ServiceType.SHAREPOINT and not location.path:
        prefix = source.address.remote_path
        # A root found by path fixes the drive-relative prefix for its children.
        if prefix is not None and location.drive_id and not source.address.service_id:
            location.path = "/".join(filter(None, (prefix, match.relative_path)))
            if location.locate_by is None:
                location.locate_by = "serviceId"
    return location


def _collect_discovery(
    sources: list[_DiscoverySource], root: Path, profile: str | None
) -> Catalog:
    result = Catalog(targets={})
    destinations: dict[Path, str] = {}
    keys = (
        (source.service, source.location.auth_profile or profile) for source in sources
    )
    with _location_clients(keys) as clients:
        for source in sources:
            location = source.location
            effective_profile = location.auth_profile or profile
            label = source.name or "root"
            try:
                item = lookup_item(
                    clients[(source.service, effective_profile)], location
                )
                if item.service_type != source.service:
                    raise ValueError("Resolved root has the wrong provider")
                matches = sorted(
                    source.matches(item),
                    key=lambda match: (match.relative_path, match.item.id),
                )
                if not matches:
                    raise ValueError("No files matched resourcePathTemplate")
                resources: dict[str, Resource] = {}
                names: dict[str, FileMatch] = {}
                for match in matches:
                    local = local_path(
                        match.relative_path, source.local, reject_symlinks=True
                    )
                    if local.exists() and not local.is_file():
                        raise ValueError(
                            f"Discovery destination is not a file: {local}"
                        )
                    if local in destinations:
                        raise ValueError(
                            f"Duplicate destination {local} for IDs "
                            f"{destinations[local]!r} and {match.item.id!r}"
                        )
                    key = _registered_name(match.relative_path)
                    previous = names.get(key.casefold())
                    if previous is not None:
                        raise ValueError(
                            f"Registered name {key!r} collides for {previous.relative_path!r} "
                            f"({previous.item.id}) and {match.relative_path!r} ({match.item.id})"
                        )
                    names[key.casefold()] = match
                    destinations[local] = match.item.id
                    resources[key] = Resource(
                        path=match.relative_path,
                        pathProperties=match.path_properties,
                        sources={
                            source.source_key: _file_source(
                                match, item, source, effective_profile
                            )
                        },
                    )
            except (
                OSError,
                ValueError,
                RemoteApiError,
                GoogleRefreshError,
                BotoCoreError,
                ClientError,
            ) as exc:
                raise ValueError(
                    f"{label} ({location.source_locator()[1]}): {exc}"
                ) from exc

            collection = result
            parent_path = None
            if source.name:
                for part in source.name.split("."):
                    parent_path = collection.effective_path(parent_path)
                    if part not in collection.catalogs:
                        collection.catalogs[part] = Catalog(targets={})
                        collection.model_fields_set.add("catalogs")
                    child = collection.catalogs[part]
                    assert isinstance(child, Catalog)
                    collection = child
            collection.path = source.local.relative_to(
                root / (parent_path or ".")
            ).as_posix()
            collection.resources = resources
            collection.sources = {
                source.source_key: location.model_copy(
                    update={
                        "resource_path_template": None,
                        "match_path_segments": False,
                    }
                )
            }

    for path, item_id in destinations.items():
        for parent in path.parents:
            if parent in destinations:
                raise ValueError(
                    f"Discovery destinations {path} ({item_id}) and "
                    f"{parent} ({destinations[parent]}) overlap"
                )
    return Catalog.model_validate(result.model_dump(by_alias=True, exclude_unset=True))


def discover_resources(
    descriptor: Path,
    *,
    root: Path | None = None,
    selector: str | None = None,
    profile: str | None = None,
) -> Catalog:
    """Find remote files and build a catalog without downloading file contents.

    The working root defaults to the current directory. A source's authProfile
    overrides profile. Every selected source must yield a match and all clients
    opened by this call are closed. Use descriptor.save to persist the result.
    """
    root = (root or Path.cwd()).resolve()
    return _collect_discovery(
        _prepare_discovery(descriptor, root, selector), root, profile
    )


DiscoveryStatus = Literal[
    "new", "changed", "renamed", "moved", "missing_from_scope", "unchanged", "unknown"
]


class DiscoveryRequest(BaseModel):
    """Metadata inventory request; no downloads or descriptor writes are implied."""

    model_config = ConfigDict(extra="forbid")
    descriptor: Path
    root: Path | None = None
    selector: str | None = None
    profile: str | None = None


class DiscoveryScan(BaseModel):
    """One scope's observed files; incomplete inventory cannot establish absence."""

    model_config = ConfigDict(extra="forbid")
    scope: str
    resources: dict[str, Resource] = Field(default_factory=dict)
    complete: bool = True
    error: str | None = None
    root: Location | None = None


class DiscoveryObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resource: str
    scope: str
    service_type: ServiceType | None = None
    service_id: str | None = None
    drive_id: str | None = None
    local_path: str | None = None
    observed: bool = True
    statuses: list[DiscoveryStatus]
    path_properties: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class DiscoveryInventory(BaseModel):
    """Positive observations from the last complete scan, keyed by provider identity on comparison."""

    model_config = ConfigDict(extra="forbid")
    roots: dict[str, str]
    files: list[DiscoveryObservation]


class ReconcileDiscoveryRequest(BaseModel):
    """Reconcile an expanded catalog against previously acquired metadata."""

    model_config = ConfigDict(extra="forbid")
    catalog: Catalog
    scans: list[DiscoveryScan]
    descriptor: Path
    root: Path


class DiscoveryResult(BaseModel):
    """Reviewable proposal; only callers explicitly requesting writes persist it.

    ``catalog`` retains expanded runtime origins. ``writes`` contains physical,
    unexpanded owner documents so a linked catalog is never flattened on save.
    """

    model_config = ConfigDict(extra="forbid")
    catalog: Catalog
    observations: list[DiscoveryObservation] = Field(default_factory=list)
    complete: bool = True
    errors: list[str] = Field(default_factory=list)
    writes: dict[Path, Catalog] = Field(default_factory=dict)
    inventory: DiscoveryInventory | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready report, with proposed owner filenames and catalog metadata."""
        return {
            "complete": self.complete,
            "errors": self.errors,
            "inventory": self.inventory.model_dump(mode="json")
            if self.inventory
            else None,
            "observations": [row.model_dump(mode="json") for row in self.observations],
            "writes": [str(path) for path in sorted(self.writes)],
            "catalog": self.catalog.model_dump(
                mode="json", by_alias=True, exclude_unset=True
            ),
        }


def _observation_metadata(match: FileMatch, scope: str) -> dict[str, Any]:
    item = match.item
    metadata: dict[str, Any] = {
        "scope": scope,
        "relativePath": match.relative_path,
        "name": item.name,
    }
    if isinstance(item, GDriveItem):
        metadata.update(item.observed_metadata)
    return metadata


def _scan_source(
    source: _DiscoverySource, *, client: Any, profile: str | None
) -> DiscoveryScan:
    scan = DiscoveryScan(scope=source.name)
    try:
        item = lookup_item(client, source.location)
        if item.service_type != source.service:
            raise ValueError(
                "Resolved root differs from the configured provider or identity"
            )
        scan.root = item._catalog_source()
        for match in source.matches(item):
            local = local_path(match.relative_path, source.local, reject_symlinks=True)
            if local.exists() and not local.is_file():
                raise ValueError(f"Discovery destination is not a file: {local}")
            key = _registered_name(match.relative_path)
            if key.casefold() in {name.casefold() for name in scan.resources}:
                raise ValueError(
                    f"Registered name collision for {match.relative_path!r}"
                )
            location = _file_source(match, item, source, profile)
            location.discovery = _DiscoveryMetadata.model_validate({
                **_observation_metadata(match, source.name),
                "rootId": item.id,
                "sourceUrl": location.uri,
            })
            scan.resources[key] = Resource(
                path=match.relative_path,
                pathProperties=match.path_properties,
                sources={source.source_key: location},
            )
    except (
        OSError,
        ValueError,
        RemoteApiError,
        GoogleRefreshError,
        BotoCoreError,
        ClientError,
    ) as exc:
        scan.complete = False
        scan.error = (
            f"{source.name or 'root'} ({source.location.source_locator()[1]}): {exc}"
        )
    scan.resources = dict(sorted(scan.resources.items()))
    return scan


def _scan_sources(
    sources: list[_DiscoverySource], profile: str | None
) -> list[DiscoveryScan]:
    keys = [
        (source.service, source.location.auth_profile or profile) for source in sources
    ]
    try:
        with _location_clients(keys) as clients:
            return [
                _scan_source(
                    source,
                    client=clients[
                        (source.service, source.location.auth_profile or profile)
                    ],
                    profile=source.location.auth_profile or profile,
                )
                for source in sources
            ]
    except (
        OSError,
        ValueError,
        RemoteApiError,
        GoogleRefreshError,
        BotoCoreError,
        ClientError,
    ) as exc:
        return [
            DiscoveryScan(scope=source.name, complete=False, error=str(exc))
            for source in sources
        ]


def _recorded_observations(source: Location) -> dict[str, Any]:
    if source.discovery is None:
        return {}
    return source.discovery.model_dump(
        by_alias=True, exclude_unset=True, exclude={"meta"}
    )


def _changed_observations(
    before: dict[str, Any], after: dict[str, Any]
) -> list[DiscoveryStatus]:
    changes: list[DiscoveryStatus] = []
    if before.get("name") is not None and before.get("name") != after.get("name"):
        changes.append("renamed")
    if before and (
        before.get("parents") != after.get("parents")
        or before.get("scope") != after.get("scope")
        or Path(before.get("relativePath") or "").parent
        != Path(after.get("relativePath") or "").parent
    ):
        changes.append("moved")
    tokens = ("version", "modifiedTime", "md5Checksum", "sha256Checksum", "mimeType")
    if any(
        key in before and key in after and before[key] != after[key] for key in tokens
    ):
        changes.append("changed")
    if not before or any(key in before and key not in after for key in tokens):
        changes.append("unknown")
    if not changes and not any(
        before.get(key) is not None and after.get(key) is not None
        for key in tokens
        if key != "mimeType"
    ):
        return ["unknown"]
    return changes or ["unchanged"]


def _catalog_at(catalog: Catalog, scope: str) -> Catalog:
    selected = find(catalog, scope) if scope else catalog
    if not isinstance(selected, Catalog):
        raise ValueError(f"Discovery scope must select a catalog: {scope!r}")
    return selected


def _discovery_destinations(catalog: Catalog, root: Path) -> dict[str, str]:
    """Validate all destinations and return working-root-relative paths for reporting."""
    root = root.resolve()
    destinations: dict[Path, str] = {}
    for row in walk(catalog):
        if not isinstance(row.model, Resource):
            continue
        assert row.effective_path is not None
        path = _local_artifact_path(row.effective_path, root)
        if path in destinations:
            raise ValueError(
                f"Duplicate discovery destination {path}: {destinations[path]} and {row.name_path}"
            )
        destinations[path] = row.name_path
    for path in destinations:
        if any(parent in destinations for parent in path.parents):
            raise ValueError(f"Overlapping discovery destination: {path}")
    return {
        name: path.relative_to(root).as_posix() for path, name in destinations.items()
    }


_LocatorKey = tuple[ServiceType, Literal["id", "path"], tuple[str, ...], str]
_Identity = tuple[ServiceType, str | None, str]


def _locator_key(address: Location) -> _LocatorKey:
    service = address.service_type
    assert service is not None
    scope: tuple[str, ...] = ()
    if service == ServiceType.S3:
        assert address.bucket is not None
        return service, "path", ("bucket", address.bucket), address.remote_path or ""
    if service == ServiceType.SHAREPOINT:
        if address.drive_id:
            scope = ("driveId", address.drive_id)
        else:
            host = urlsplit(address.path or "").hostname or ""
            scope = (
                "siteId" if address.site_id else "site",
                address.site_id or (address.site or "").casefold(),
                (address.drive or "").casefold(),
                host,
            )
    if address.service_id:
        return service, "id", scope, address.service_id
    if service == ServiceType.GOOGLE_DRIVE:
        if address.root_id:
            scope = ("rootId", address.root_id)
        elif address.drive_id:
            scope = ("driveId", address.drive_id)
        elif address.drive:
            scope = ("drive", address.drive.lower().replace(" ", "").strip())
    path = address.remote_path or ""
    return (
        service,
        "path",
        scope,
        path.casefold() if service == ServiceType.SHAREPOINT else path,
    )


def _observed_keys(location: Location) -> set[_LocatorKey]:
    authoritative, _ = location.source_locator()
    address = source_address(location)
    if address is None:
        raise ValueError("A discovery observation requires a provider source")
    keys = {_locator_key(address)}
    for field in ("path", "uri", "serviceId"):
        if (
            field == authoritative
            or getattr(location, "service_id" if field == "serviceId" else field)
            is None
        ):
            continue
        try:
            companion = source_address(location.model_copy(update={"locate_by": field}))
        except ValueError:
            # A provider web link or display path need not be an address Fileroute can resolve.
            continue
        if companion is None:
            continue
        key = _locator_key(companion)
        if companion.service_id and companion.service_id != location.service_id:
            continue
        if (
            field == "uri"
            and key[1] == "path"
            and location.path is not None
            and key[3]
            != (
                location.path.casefold()
                if key[0] == ServiceType.SHAREPOINT
                else location.path
            )
        ):
            continue
        keys.add(key)
        if (
            key[0] == ServiceType.GOOGLE_DRIVE
            and key[1] == "path"
            and companion.root_id is not None
            and companion.root_id == companion.drive_id
        ):
            keys.add((key[0], "path", ("driveId", companion.root_id), key[3]))
    return keys


def _root_keys(owner: Catalog, scan: DiscoveryScan) -> set[_LocatorKey]:
    if scan.root is None:
        return set()
    keys = _observed_keys(scan.root)
    if len(owner.sources or {}) == 1:
        (source,) = (owner.sources or {}).values()
        address = source_address(source)
        if address is not None:
            keys.add(_locator_key(address))
    if scan.root.service_type == ServiceType.GOOGLE_DRIVE and scan.root.service_id:
        keys.add((
            ServiceType.GOOGLE_DRIVE,
            "path",
            ("rootId", scan.root.service_id),
            "",
        ))
        if scan.root.drive_id == scan.root.service_id:
            keys.add((
                ServiceType.GOOGLE_DRIVE,
                "path",
                ("driveId", scan.root.service_id),
                "",
            ))
    return {key for key in keys if key[1] == "path"}


def _observed_identity(
    service: ServiceType | None, drive_id: str | None, item_id: str | None
) -> _Identity:
    if (
        service is None
        or not item_id
        or (service == ServiceType.SHAREPOINT and not drive_id)
    ):
        raise ValueError("Discovery observation needs a provider and scoped serviceId")
    return service, drive_id if service == ServiceType.SHAREPOINT else None, item_id


def _covered_path(
    source: Location, locator: _LocatorKey, owner: Catalog, roots: set[_LocatorKey]
) -> bool:
    service, _, namespace, value = locator
    address = source_address(source)
    if address is None or not address.remote_path:
        return False
    template_source = (
        next(iter((owner.sources or {}).values()))
        if len(owner.sources or {}) == 1
        else None
    )
    for root_service, _, root_namespace, prefix in roots:
        prefix = prefix.rstrip("/")
        if (
            root_service != service
            or root_namespace != namespace
            or (prefix and not value.startswith(prefix + "/"))
        ):
            continue
        if template_source is None or template_source.resource_path_template is None:
            return True
        parts = address.remote_path.split("/")
        relative = "/".join(parts[len(prefix.split("/")) :] if prefix else parts)
        if match_source_path(template_source, relative) is not None:
            return True
    return False


def reconcile_discovery(request: ReconcileDiscoveryRequest) -> DiscoveryResult:
    """Preserve registered identity and authored resource metadata while updating observations.

    Missing means absent from a successfully scanned scope, not deleted remotely.
    No descriptors or artifact bytes are written. This function compares metadata;
    it never claims a provider version is a downloaded-content checksum.
    """
    catalog = request.catalog.model_copy(deep=True)
    existing: dict[_LocatorKey, tuple[Catalog, str, str, Resource]] = {}
    existing_scopes: dict[_LocatorKey, str] = {}
    scopes = {scan.scope for scan in request.scans}
    for scope in sorted(scopes):
        owner = _catalog_at(catalog, scope)
        for row in walk(owner):
            if not isinstance(row.model, Resource):
                continue
            resource = row.model
            if len(resource.sources or {}) != 1:
                # Manually authored non-transfer products remain outside inventory.
                continue
            (source,) = (resource.sources or {}).values()
            address = source_address(source)
            if address is None:
                continue
            locator = _locator_key(address)
            parent_scope = (
                row.name_path.rsplit(".", 1)[0] if "." in row.name_path else ""
            )
            parent = _catalog_at(owner, parent_scope)
            name = row.name_path.rsplit(".", 1)[-1]
            registered = ".".join(filter(None, (scope, row.name_path)))
            if locator in existing and existing[locator][2] != registered:
                raise ValueError(f"Duplicate source locator {locator}: {registered}")
            existing[locator] = parent, name, registered, resource
            existing_scopes[locator] = scope

    result = DiscoveryResult(catalog=catalog)
    seen: set[_Identity] = set()
    matched: set[_LocatorKey] = set()
    scan_by_scope = {scan.scope: scan for scan in request.scans}
    roots_by_scope = {}
    for scan in request.scans:
        owner = _catalog_at(catalog, scan.scope)
        roots = roots_by_scope[scan.scope] = _root_keys(owner, scan)
        if not scan.complete:
            result.complete = False
            result.errors.append(
                scan.error or f"Incomplete discovery scope: {scan.scope or 'root'}"
            )
        for key, observed in scan.resources.items():
            if len(observed.sources or {}) != 1:
                raise ValueError("Discovered resources require exactly one source")
            (fresh,) = (observed.sources or {}).values()
            identity = _observed_identity(
                fresh.service_type, fresh.drive_id, fresh.service_id
            )
            if identity in seen:
                raise ValueError(f"Remote identity observed more than once: {identity}")
            seen.add(identity)
            metadata = _recorded_observations(fresh)
            keys = _observed_keys(fresh)
            relative = metadata.get("relativePath")
            if isinstance(relative, str):
                keys.update(
                    (
                        service,
                        kind,
                        scope,
                        "/".join(
                            filter(
                                None,
                                (
                                    prefix.rstrip("/"),
                                    relative.casefold()
                                    if service == ServiceType.SHAREPOINT
                                    else relative,
                                ),
                            )
                        ),
                    )
                    for service, kind, scope, prefix in roots
                    if service == identity[0]
                )
                if identity[0] == ServiceType.SHAREPOINT:
                    keys.update(
                        (service, "id", scope, identity[2])
                        for service, _, scope, _ in roots
                        if service == identity[0]
                    )
            matching_keys = keys & existing.keys()
            if len(matching_keys) > 1 or matching_keys & matched:
                raise ValueError(f"Ambiguous discovery match for {identity}")
            if matching_keys:
                (locator,) = matching_keys
                matched.add(locator)
                parent, name, registered, resource = existing[locator]
                ((source_key, source),) = (resource.sources or {}).items()
                prior = _recorded_observations(source)
                statuses = _changed_observations(prior, metadata)
                if (
                    source.service_id not in (None, identity[2])
                    and "changed" not in statuses
                ):
                    statuses = [
                        status for status in statuses if status != "unchanged"
                    ] + ["changed"]
                updated_source = refresh_source(
                    source,
                    ResolvedLocation(
                        identity[0],
                        fresh.path,
                        identity[2],
                        fresh.entity_type,
                        {
                            field: value
                            for field in ("drive_id", "site_id", "root_id", "bucket")
                            if (value := getattr(fresh, field)) is not None
                        },
                        fresh.uri,
                    ),
                )
                updated_source.discovery = (
                    fresh.discovery.model_copy(deep=True)
                    if fresh.discovery is not None
                    else _DiscoveryMetadata()
                )
                if source.discovery is not None and (
                    source.discovery.meta or "meta" in source.discovery.model_fields_set
                ):
                    updated_source.discovery.meta = source.discovery.meta.copy()
                resource = resource.model_copy(
                    update={
                        "sources": {source_key: updated_source},
                        "path_properties": observed.path_properties,
                    }
                )
                parent.resources[name] = resource
            else:
                resource = observed.model_copy(deep=True)
                if key.casefold() in {
                    name.casefold() for name in (*owner.resources, *owner.catalogs)
                }:
                    raise ValueError(
                        f"Discovery registered name {key!r} already exists in {scan.scope or 'root'}"
                    )
                owner.resources[key] = resource
                owner.model_fields_set.add("resources")
                registered = ".".join(filter(None, (scan.scope, key)))
                statuses = ["new"]
            result.observations.append(
                DiscoveryObservation(
                    resource=registered,
                    scope=scan.scope,
                    service_type=identity[0],
                    service_id=identity[2],
                    drive_id=identity[1],
                    statuses=statuses,
                    path_properties=observed.path_properties or {},
                    metadata=metadata,
                )
            )
    for locator, (_, _, registered, resource) in existing.items():
        if locator in matched:
            continue
        (source,) = (resource.sources or {}).values()
        prior = _recorded_observations(source)
        scope = prior.get("scope")
        if scope is None:
            scope = existing_scopes[locator]
        scan = scan_by_scope.get(scope)
        if scan is None:
            continue
        service, kind, namespace, value = locator
        roots = roots_by_scope[scope]
        if kind == "id":
            covered = scan.root is None or (
                scan.root.service_type == service
                and (
                    service != ServiceType.SHAREPOINT
                    or namespace == ("driveId", scan.root.drive_id)
                    or any(
                        root_service == service and root_namespace == namespace
                        for root_service, _, root_namespace, _ in roots
                    )
                )
            )
        else:
            covered = _covered_path(source, locator, _catalog_at(catalog, scope), roots)
        result.observations.append(
            DiscoveryObservation(
                resource=registered,
                scope=scope,
                service_type=service,
                service_id=value if kind == "id" else source.service_id,
                drive_id=source.drive_id if service == ServiceType.SHAREPOINT else None,
                observed=False,
                statuses=[
                    "missing_from_scope" if scan.complete and covered else "unknown"
                ],
                metadata=prior,
                error=scan.error,
            )
        )
    for scan in request.scans:
        if not scan.complete and not any(
            row.scope == scan.scope for row in result.observations
        ):
            result.observations.append(
                DiscoveryObservation(
                    resource=scan.scope or "root",
                    scope=scan.scope,
                    statuses=["unknown"],
                    observed=False,
                    error=scan.error,
                )
            )
    destinations = _discovery_destinations(catalog, request.root)
    for observation in result.observations:
        if observation.service_type is not None:
            observation.local_path = destinations[observation.resource]
    return result


def _owned_writes(
    before: Catalog, after: Catalog, descriptor: Path
) -> dict[Path, Catalog]:
    """Update direct resource maps in physical owners, retaining links."""
    writes: dict[Path, Catalog] = {}
    previous = {row.json_pointer: row for row in walk(before, include_self=True)}
    for row in walk(after, include_self=True):
        if not isinstance(row.model, Catalog) or row.json_pointer not in previous:
            continue
        old = previous[row.json_pointer]
        assert isinstance(old.model, Catalog)
        dump = {
            key: value.model_dump(by_alias=True, exclude_unset=True)
            for key, value in row.model.resources.items()
        }
        old_dump = {
            key: value.model_dump(by_alias=True, exclude_unset=True)
            for key, value in old.model.resources.items()
        }
        if dump == old_dump:
            continue
        path = old.origin_descriptor or descriptor.resolve()
        if path not in writes:
            writes[path] = load(path)
        target = _catalog_at(writes[path], old.origin_pointer)
        target.resources = {
            key: value.model_copy(deep=True)
            for key, value in row.model.resources.items()
        }
        target.model_fields_set.add("resources")
    return writes


def discover_report(
    descriptor: Path,
    *,
    root: Path | None = None,
    selector: str | None = None,
    profile: str | None = None,
    previous: DiscoveryInventory | None = None,
    client: BaseClient | None = None,
) -> DiscoveryResult:
    """Acquire remote metadata and propose stable-identity catalog reconciliation.

    This is a report-only operation. Persist ``result.writes`` only after explicit
    caller authorization and only for a complete scan. Raw bytes are never pulled.
    ``discover_resources`` retains its original separate-output catalog behavior.
    """
    request = DiscoveryRequest(
        descriptor=descriptor, root=root, selector=selector, profile=profile
    )
    root = (request.root or Path.cwd()).resolve()
    before = load(request.descriptor, resolve_references=True)
    sources = _prepare_discovery(request.descriptor, root, request.selector)
    roots = {
        source.name: (
            source.address.service_id
            if source.service == ServiceType.GOOGLE_DRIVE and source.address.service_id
            else source.location.uri
            if source.location.source_locator()[0] == "uri"
            else json.dumps(_locator_key(source.address))
        )
        for source in sources
    }
    if previous is not None and previous.roots != roots:
        raise ValueError("Discovery inventory belongs to different source roots")
    if client is None:
        scans = _scan_sources(sources, request.profile)
    else:
        if len(sources) != 1:
            raise ValueError("An explicit client requires exactly one discovery source")
        scans = [
            _scan_source(
                sources[0],
                client=client,
                profile=sources[0].location.auth_profile or profile,
            )
        ]
    result = reconcile_discovery(
        ReconcileDiscoveryRequest(
            catalog=before, scans=scans, descriptor=request.descriptor, root=root
        )
    )
    positives = [row for row in result.observations if row.observed and row.service_id]
    if previous is not None:
        prior = {
            _observed_identity(row.service_type, row.drive_id, row.service_id): row
            for row in previous.files
        }
        if len(prior) != len(previous.files):
            raise ValueError(
                "Duplicate provider identity in previous discovery inventory"
            )
        by_registration = {
            (row.scope, row.resource): identity for identity, row in prior.items()
        }
        authored = {
            row.name_path: next(iter((row.model.sources or {}).values()))
            for row in walk(before)
            if isinstance(row.model, Resource) and len(row.model.sources or {}) == 1
        }
        for row in positives:
            identity = _observed_identity(
                row.service_type, row.drive_id, row.service_id
            )
            source = authored.get(row.resource)
            registered = by_registration.get((row.scope, row.resource))
            if registered is not None and registered in prior and source is not None:
                address = source_address(source)
                if address is not None and _locator_key(address)[1] == "path":
                    old = prior.pop(registered)
                    row.statuses = _changed_observations(old.metadata, row.metadata)
                    if registered != identity and "changed" not in row.statuses:
                        row.statuses = [
                            status for status in row.statuses if status != "unchanged"
                        ]
                        row.statuses.append("changed")
                    continue
            old = prior.pop(identity, None)
            if old:
                row.statuses = _changed_observations(old.metadata, row.metadata)
            elif "changed" not in row.statuses:
                row.statuses = ["new"]
        existing = {
            _observed_identity(row.service_type, row.drive_id, row.service_id)
            for row in result.observations
            if row.service_type
            and row.service_id
            and (row.service_type != ServiceType.SHAREPOINT or row.drive_id)
        }
        by_scope = {scan.scope: scan for scan in scans}
        templates = {source.name: source.location for source in sources}
        for identity, old in prior.items():
            if identity not in existing:
                scan = by_scope.get(old.scope)
                if scan is None:
                    raise ValueError(
                        f"Unknown scope in previous discovery inventory: {old.scope!r}"
                    )
                relative = old.metadata.get("relativePath")
                covered = not isinstance(relative, str) or (
                    match_source_path(templates[old.scope], relative) is not None
                )
                result.observations.append(
                    old.model_copy(
                        update={
                            "observed": False,
                            "statuses": [
                                "missing_from_scope"
                                if scan.complete and covered
                                else "unknown"
                            ],
                            "error": scan.error,
                        }
                    )
                )
    if result.complete:
        result.inventory = DiscoveryInventory(roots=roots, files=positives)
    result.writes = _owned_writes(before, result.catalog, request.descriptor)
    return result


__all__ = [
    "discover_resources",
    "match_source_path",
    "DiscoveryInventory",
    "DiscoveryStatus",
    "DiscoveryRequest",
    "DiscoveryScan",
    "DiscoveryObservation",
    "ReconcileDiscoveryRequest",
    "DiscoveryResult",
    "reconcile_discovery",
    "discover_report",
]
