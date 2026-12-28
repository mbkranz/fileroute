"""Provider-neutral locator resolution and read-only item lookup."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from string import Formatter
from urllib.parse import urlparse

from parse import Parser
from parse import compile as compile_template

from fileroute.clients import client_class_for
from fileroute.clients.base import BaseClient
from fileroute.item import ServiceItem
from fileroute.models import _URI_PATTERN, Catalog, Location, ServiceType

_SOURCE_SCOPE_FIELDS = ("site", "site_id", "drive", "drive_id", "root_id", "bucket")


def _compile_template(template: str) -> Parser:
    """Validate format syntax before parse's permissive literal handling."""
    try:
        for _, _, _, conversion in Formatter().parse(template):
            if conversion is not None:
                raise ValueError("field conversions such as !r are unsupported")
        parser = compile_template(template, case_sensitive=True)
        # parse compiles the final regular expression lazily.
        parser.parse("")
        return parser
    except (ValueError, re.error, NotImplementedError) as exc:
        raise ValueError(f"Invalid resourcePathTemplate {template!r}: {exc}") from exc


def _normalized_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _template_path(path: str, template: str, base: str | None) -> str | None:
    """Keep URI/absolute patterns whole; scope relative ones by path components."""
    path = _normalized_path(path)
    if any(part == ".." for part in path.split("/")):
        return None
    if (
        "://" in template
        or template.startswith("/")
        or re.match(r"^[A-Za-z]:/", template)
    ):
        return path
    root = _normalized_path(base or "").rstrip("/")
    if not root or root == ".":
        return path
    if path == root:
        return ""
    prefix = root + "/"
    return path[len(prefix) :] if path.startswith(prefix) else None


def resolve_path_properties(catalog: Catalog) -> None:
    """Derive resource metadata in place without I/O or changing authored paths.

    The nearest declared template applies to descendants, relative to the path
    of the catalog that declares it. Absolute templates match the whole path.
    Discovery captures describe the remote file and take precedence. Local
    templates match the complete path and never generate transfer paths.
    """

    def descend(
        current: Catalog,
        parent: str | None = None,
        inherited: tuple[str, str | None, Parser] | None = None,
    ) -> None:
        directory = current.effective_path(parent)
        context = inherited
        if current.resource_path_template is not None:
            template = _normalized_path(current.resource_path_template)
            context = (template, directory, _compile_template(template))
        if context is not None:
            template, base, parser = context
            for resource in current.resources.values():
                if any(
                    source.discovery is not None
                    for source in (resource.sources or {}).values()
                ):
                    continue
                effective = resource.effective_path(directory)
                assert effective is not None
                candidate = _template_path(effective, template, base)
                match = parser.parse(candidate) if candidate is not None else None
                resource.path_properties = match.named if match else {}
        for child in current.catalogs.values():
            if isinstance(child, Catalog):
                descend(child, directory, context)

    descend(catalog)


@dataclass(frozen=True)
class ResolvedLocation:
    service_type: ServiceType
    remote_path: str | None = None
    service_id: str | None = None
    entity_type: str | None = None
    context: dict[str, str] = field(default_factory=dict)
    uri: str | None = None

    @classmethod
    def from_location(cls, location: Location) -> "ResolvedLocation":
        if location.service_type is None:
            raise ValueError(f"Location has no serviceType: {location.path!r}")
        return cls(
            location.service_type,
            location.remote_path,
            location.service_id,
            location.entity_type,
            {
                key: value
                for key in ("site", "site_id", "drive", "drive_id", "bucket")
                if (value := getattr(location, key)) is not None
            },
        )

    def apply(self, location: Location) -> None:
        """Merge known fields, rejecting contradictory authored metadata."""
        values = {
            "service_type": self.service_type,
            "remote_path": self.remote_path,
            "service_id": self.service_id,
            "entity_type": self.entity_type,
            **self.context,
        }
        for field_name, value in values.items():
            if value is None:
                continue
            old = getattr(location, field_name)
            if old is not None and old != value:
                label = location.__class__.model_fields[field_name].alias or field_name
                raise ValueError(
                    f"{label} {old!r} conflicts with resolved value {value!r} for {location.path!r}"
                )
            setattr(location, field_name, value)


_Identity = tuple[ServiceType, str | None, str]


def _observed_identity(
    service: ServiceType | None, drive_id: str | None, item_id: str | None
) -> _Identity:
    if (
        service is None
        or not item_id
        or (service == ServiceType.SHAREPOINT and not drive_id)
    ):
        raise ValueError("Remote identity needs a provider and scoped serviceId")
    return service, drive_id if service == ServiceType.SHAREPOINT else None, item_id


def destination_key(address: Location, child: Path | None) -> tuple:
    """Compare IDs exactly. Only SharePoint names are case-insensitive."""
    service = address.service_type
    if service == ServiceType.S3:
        return service, address.bucket, address.remote_path
    suffix = child.as_posix() if child else None

    def name(value: str | None) -> str | None:
        return (
            value.casefold() if value and service == ServiceType.SHAREPOINT else value
        )

    if address.service_id:
        return _observed_identity(service, address.drive_id, address.service_id), name(
            suffix
        )
    return (
        service,
        name(urlparse(address.path or "").hostname),
        address.site_id,
        name(address.site),
        address.drive_id,
        name(address.drive),
        address.root_id,
        name(address.remote_path),
        name(suffix),
    )


def relative_path(path: str) -> str:
    """Normalize a remote path without changing the authored locator."""
    normalized = path.replace("\\", "/").strip("/")
    parts = normalized.split("/") if normalized else []
    if any(part in {".", ".."} for part in parts) or path.startswith(("/", "\\")):
        raise ValueError(f"Unsafe or absolute remote path: {path!r}")
    return "/".join(part for part in parts if part)


def _infer_service(uri: str) -> ServiceType | None:
    return next(
        (
            service
            for service in ServiceType
            if client_class_for(service).recognizes_url(uri)
        ),
        None,
    )


def parse_location(location: Location, *, required: bool = False) -> Location:
    """Parse a target address without constructing clients or authenticating."""
    if (
        location.uri
        or location.locate_by
        or (location.service_id and not location.path)
    ):
        return target_address(location)
    location = location.model_copy(deep=True)
    path = location.target_path()
    inferred = _infer_service(path)
    if inferred is not None and location.service_type not in (None, inferred):
        raise ValueError(
            f"serviceType {location.service_type} conflicts with URL {path}"
        )
    if location.service_type is None:
        if inferred is None:
            if required:
                raise ValueError(
                    f"Cannot resolve target {location.path!r}; set serviceType and "
                    "provider namespace fields, or use a supported remote URL"
                )
            return location
        location.service_type = inferred
    # Explicit providers may use nonstandard HTTP links, but local paths need
    # enough namespace context to avoid searching an entire remote account.
    result = client_class_for(location.service_type).parse_location(location)
    result.apply(location)
    return location


def source_address(source: Location) -> Location | None:
    """Prepare a provider address from the selected source locator and its scope.

    The private execution copy uses the same resolved address fields as the
    provider adapters' target calls. It is never written to a descriptor.
    """
    field, value = source.source_locator()
    inferred = _infer_service(value) if field == "uri" else None
    if inferred is not None and source.service_type not in (None, inferred):
        raise ValueError(
            f"serviceType {source.service_type} conflicts with URI {value}"
        )
    service = inferred or source.service_type
    if source.root_id is not None and service != ServiceType.GOOGLE_DRIVE:
        raise ValueError("Source rootId requires GoogleDrive")
    if service is None:
        if field == "serviceId" or (
            field == "path"
            and any((
                source.bucket,
                source.site,
                source.site_id,
                source.drive,
                source.drive_id,
            ))
        ):
            raise ValueError(f"Source {field} {value!r} requires serviceType")
        return None
    if field == "uri" and inferred is None:
        raise ValueError(f"Unsupported {service} source URI: {value!r}")

    address = Location(serviceType=service, entityType=source.entity_type)
    if field == "path":
        address.path = value
        address.bucket = source.bucket
        address.root_id = source.root_id
    elif field == "uri":
        address.path = value
    else:
        address.service_id = value
    if field == "path" or (field == "serviceId" and service == ServiceType.SHAREPOINT):
        address.site, address.site_id = source.site, source.site_id
        address.drive, address.drive_id = source.drive, source.drive_id
    client_class_for(service).parse_location(address, source=True).apply(address)
    return address


def _target_uri(target: Location) -> str:
    """Spell a legacy URL as a URI without changing the provider's object identity."""
    path = target.path
    assert path is not None
    if _infer_service(path) != ServiceType.S3:
        return path
    from fileroute.clients.s3 import S3Client, _s3_uri

    bucket, key = S3Client._target_bucket_key(target, exact_file=False)
    if (
        key
        and not key.endswith("/")
        and target.entity_type not in {"Directory", "Container"}
    ):
        bucket, key = S3Client._target_bucket_key(target, exact_file=True)
    elif key and not key.endswith("/"):
        key += "/"
    return _s3_uri(bucket, key)


def _authored_target(target: Location) -> Location:
    if (
        target.path
        and re.match(_URI_PATTERN, target.path)
        and not target.uri
        and not target.locate_by
    ):
        # Retain conflict checks for the transitional URL-in-path spelling.
        parse_location(target.model_copy(deep=True), required=True)
        data = target.model_dump(exclude_unset=True)
        data.pop("path")
        data["uri"] = _target_uri(target)
        data.pop("remote_path", None)
        if target.service_id:
            data["locate_by"] = "uri"
        return Location.model_validate(data)
    return target


def target_address(target: Location) -> Location:
    """Resolve only the authored binding into a private provider execution address."""
    if target.entity_type == "Form" and target.service_type == ServiceType.SHAREPOINT:
        from fileroute.clients.sharepoint import SharePointClient

        if not target.uri or target.source_locator()[0] != "uri":
            raise ValueError("A SharePoint form needs a canonical list URI")
        SharePointClient.parse_list_url(target.uri)
        return target.model_copy(deep=True)
    if (
        target.path
        and re.match(_URI_PATTERN, target.path)
        and not target.uri
        and not target.locate_by
    ):
        address = parse_location(target.model_copy(deep=True), required=True)
    elif (
        target.uri
        and target.service_type
        and _infer_service(target.uri) is None
        and target.source_locator()[0] == "uri"
    ):
        address = parse_location(
            Location(
                path=target.uri,
                serviceType=target.service_type,
                entityType=target.entity_type,
            ),
            required=True,
        )
    else:
        address = source_address(target)
        if address is None:
            raise ValueError(
                "Cannot resolve target; set serviceType and provider namespace fields"
            )
    if target.format is not None:
        address.format = target.format
    if target.auth_profile is not None:
        address.auth_profile = target.auth_profile
    if (
        address.service_type == ServiceType.S3
        and address.remote_path is not None
        and (target.uri or target.locate_by or not target.path)
    ):
        # The SDK receives the resolved bucket and literal key.
        address.path = address.remote_path
    return address


def _observed_source_path(path: str | None) -> str | None:
    # An S3 key can itself look like a URL. Keep it addressable by URI or ID.
    return path if path and not re.match(_URI_PATTERN, path) else None


def _source_with_metadata(
    source: Location, metadata: ResolvedLocation, *, verified: bool
) -> Location:
    field, _ = source.source_locator()
    data = source.model_dump(exclude_unset=True)
    if source.meta:
        data["meta"] = source.meta
    if source.discovery is not None and source.discovery.meta:
        data["discovery"] = source.discovery
    fields = {
        "path": _observed_source_path(metadata.remote_path),
        "uri": metadata.uri,
        "service_id": metadata.service_id,
    }
    authored = "service_id" if field == "serviceId" else field
    for name, value in fields.items():
        if name == authored:
            continue
        if value is not None and (verified or data.get(name) is None):
            data[name] = value
        elif value is None and verified:
            data.pop(name, None)

    # Do not let an observed drive ID change a name-bound lookup, or a displayed
    # path change the namespace of an ID that requires one.
    if field != "path" and not (
        field == "serviceId" and metadata.service_type == ServiceType.SHAREPOINT
    ):
        if verified:
            for key in _SOURCE_SCOPE_FIELDS:
                if key not in metadata.context:
                    data.pop(key, None)
        for key, value in metadata.context.items():
            if verified or data.get(key) is None:
                data[key] = value
    data["service_type"] = metadata.service_type
    if metadata.entity_type is not None:
        data["entity_type"] = metadata.entity_type
    if (
        sum(data.get(name) is not None for name in fields) > 1
        and source.locate_by is None
    ):
        data["locate_by"] = field
    return Location.model_validate(data)


def preview_source(source: Location, address: Location) -> Location:
    """Report facts derivable from the authoritative address without verifying it."""
    return _source_with_metadata(
        source, ResolvedLocation.from_location(address), verified=False
    )


def refresh_source(source: Location, metadata: ResolvedLocation) -> Location:
    """Refresh provider metadata while preserving the selected locator."""
    return _source_with_metadata(source, metadata, verified=True)


def lookup_item(client: BaseClient, location: Location) -> ServiceItem:
    """Read the item using the selected source locator."""
    address = source_address(location)
    if address is None:
        raise ValueError(f"Source cannot be pulled: {location.source_locator()[1]!r}")
    item = client.get_item(address)
    if isinstance(item, ServiceItem):
        if item.service_type != address.service_type:
            raise ValueError(f"Provider returned an item from {item.service_type}")
        if address.service_id and item.id != address.service_id:
            raise ValueError(
                f"Provider returned a different item for {address.service_id!r}"
            )
    return item


def check_source_boundaries(
    client: BaseClient, item: ServiceItem, boundaries: tuple[Location, ...]
) -> None:
    for loc in reversed(boundaries):
        boundary = lookup_item(client, loc)
        item.require_descendant_of(boundary)
        item = boundary


def resolve_online(location: Location, client: BaseClient) -> Location:
    """Verify a target's metadata without transfer side effects."""
    parsed = target_address(location)
    metadata = client.resolve_location(parsed)
    if (
        parsed.service_type != metadata.service_type
        or (parsed.service_id and parsed.service_id != metadata.service_id)
        or (parsed.entity_type and parsed.entity_type != metadata.entity_type)
    ):
        raise ValueError("Provider returned a different target identity or type")
    return refresh_source(_authored_target(location), metadata)


__all__ = [
    "resolve_path_properties",
    "ResolvedLocation",
    "parse_location",
    "target_address",
    "resolve_online",
    "check_source_boundaries",
    "lookup_item",
    "relative_path",
]
