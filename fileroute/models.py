from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    WrapSerializer,
    field_validator,
    model_serializer,
    model_validator,
)

CATALOG_PROFILE = "fileroute-catalog"
_MIGRATION_HINT = "run fileroute migrate INPUT OUTPUT_DIR"
_ARTIFACT_LEGACY_FIELDS = (
    "name",
    "$ref",
    "descriptor",
    "_cache",
    "cache",
    "accessURL",
    "accessUrl",
    "packages",
    "serviceType",
    "serviceId",
    "syncTarget",
)


class ServiceType(StrEnum):
    GOOGLE_DRIVE = "GoogleDrive"
    SHAREPOINT = "SharePoint"
    S3 = "S3"


def _service_alias(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    key = value.strip().casefold().replace("_", "").replace("-", "").replace(" ", "")
    return {
        "google": ServiceType.GOOGLE_DRIVE,
        "drive": ServiceType.GOOGLE_DRIVE,
        "gdrive": ServiceType.GOOGLE_DRIVE,
        **{item.value.casefold(): item for item in ServiceType},
    }.get(key, value)


ENTITY_TYPE_ALIASES = {
    "file": "File",
    "object": "File",
    "blob": "File",
    "document": "File",
    "spreadsheet": "File",
    "directory": "Directory",
    "folder": "Directory",
    "container": "Container",
    "bucket": "Container",
}


# ---------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------


def _require_non_empty(value: str, field_name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} must be a non-empty string")
    return normalized


def normalize_entity_type(value: str | None) -> str | None:
    """Normalize OpenMetadata-style drive/storage entity names."""
    if value is None:
        return None

    normalized = _require_non_empty(value, "entityType")
    key = normalized.replace(" ", "").replace(".", "").lower()
    return ENTITY_TYPE_ALIASES.get(key, normalized[:1].upper() + normalized[1:])


ServiceTypeField = Annotated[ServiceType, BeforeValidator(_service_alias)]
EntityTypeValue = Annotated[str, BeforeValidator(normalize_entity_type)]


class _Metadata(BaseModel):
    """Structured descriptor fields with one namespace for custom metadata."""

    model_config = ConfigDict(
        extra="forbid", populate_by_name=True, allow_inf_nan=False
    )
    meta: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="Custom JSON metadata. Fileroute does not use it for operations.",
    )


LocatorField = Literal["path", "uri", "serviceId"]
_LOCATOR_FIELDS: tuple[LocatorField, ...] = ("path", "uri", "serviceId")
_URI_PATTERN = r"^[A-Za-z][A-Za-z0-9+.-]*://"
_SOURCE_URI_PATTERN = _URI_PATTERN + r"[^/?#\s]+"


class _DiscoveryMetadata(_Metadata):
    """Recorded provider observations used to reconcile discovery scans."""

    scope: str | None = None
    relative_path: str | None = Field(default=None, alias="relativePath")
    name: str | None = None
    root_id: str | None = Field(default=None, alias="rootId")
    source_url: str | None = Field(default=None, alias="sourceUrl")
    mime_type: str | None = Field(default=None, alias="mimeType")
    parents: list[str] | None = None
    app_properties: dict[str, str] | None = Field(default=None, alias="appProperties")
    version: str | int | None = None
    modified_time: str | None = Field(default=None, alias="modifiedTime")
    md5_checksum: str | None = Field(default=None, alias="md5Checksum")
    sha256_checksum: str | None = Field(default=None, alias="sha256Checksum")


class Location(_Metadata):
    """Upstream input or downstream destination, with optional provider metadata.

    Both directions select an authoritative URI, scoped path or stable ID.
    """

    model_config = ConfigDict(title="Source or target location")

    path: str | None = Field(
        default=None,
        min_length=1,
        description="Provider-scoped path, or local provenance for a source.",
        examples=["monthly/report.csv", "docs/report.qmd"],
    )
    uri: str | None = Field(
        default=None,
        pattern=_SOURCE_URI_PATTERN,
        description="Provider locator or external provenance link. Shared by sources and targets.",
        examples=["s3://example-reports/monthly/report.csv"],
    )
    format: str | None = Field(
        default=None,
        description="Optional file format hint, such as docx or md, when a remote URL has no filename. Pull/push infer the built-in DOCX/Markdown conversion from endpoint formats; folder targets use this as the desired child file format.",
        examples=["docx", "md"],
    )
    service_type: ServiceTypeField | None = Field(
        default=None,
        alias="serviceType",
        description="Remote provider. Supported URLs infer this during offline resolution; provider-scoped paths require an explicit serviceType.",
        examples=["GoogleDrive", "SharePoint", "S3"],
    )
    resource_path_template: str | None = Field(
        default=None,
        alias="resourcePathTemplate",
        pattern=r"\S",
        description="Full-match parse template relative to this source's remote directory or prefix. Use on a Catalog source with discover.",
        examples=["{environment}/{survey_id}/definition_v{revision:d}.json"],
    )
    match_path_segments: bool = Field(
        default=False,
        alias="matchPathSegments",
        strict=True,
        description="Require remote paths to have the same number of segments as the source template.",
    )
    auth_profile: str | None = Field(
        default=None,
        alias="authProfile",
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
        strict=True,
        description="Local authentication profile name, overriding the run's profile default. Credentials stay outside the descriptor. Static schemas check the name pattern; they do not discover private profile names or verify the identity.",
        examples=["work-reader", "archive-reader"],
    )
    service_id: str | None = Field(
        default=None,
        alias="serviceId",
        description="Provider item identifier; S3 uses bucket:key. Authoritative when it is the sole locator or locateBy selects it.",
        examples=["example-reports:monthly/report.csv"],
    )
    locate_by: LocatorField | None = Field(
        default=None,
        alias="locateBy",
        description="Select the authoritative locator. Required when multiple locator fields are present.",
        examples=["path", "uri", "serviceId"],
    )
    entity_type: EntityTypeValue | None = Field(
        default=None,
        alias="entityType",
        description="Provider entity kind, commonly File, Directory, or Container. A resource target marked Directory/Container receives the local filename below that destination.",
        examples=["File", "Directory", "Container"],
    )
    remote_path: str | None = Field(
        default=None,
        alias="remotePath",
        description="Target-only resolved path within the remote namespace.",
        examples=["monthly/report.csv"],
    )
    site: str | None = Field(
        default=None,
        description="SharePoint site name for scoped lookup, used with drive or driveId.",
        examples=["data"],
    )
    site_id: str | None = Field(
        default=None,
        alias="siteId",
        description="Resolved Microsoft Graph site identifier. Avoids repeating site-name lookup.",
    )
    drive: str | None = Field(
        default=None,
        description="SharePoint document-library name or Google Drive name. Use My Drive for the user's Google Drive; duplicate names may require driveId.",
        examples=["Shared Documents", "My Drive"],
    )
    drive_id: str | None = Field(
        default=None,
        alias="driveId",
        description="Resolved SharePoint or Google shared-drive identifier, used to scope item lookup.",
    )
    root_id: str | None = Field(
        default=None,
        alias="rootId",
        pattern=r"\S",
        description="Google Drive folder ID. A source located by path uses this folder as its root.",
        examples=["FOLDER_ID"],
    )
    bucket: str | None = Field(
        default=None,
        description="S3 bucket namespace, required for S3 paths that are not full URLs.",
        examples=["example-reports"],
    )
    discovery: _DiscoveryMetadata | None = Field(
        default=None,
        description="Provider observations written by discovery for reconciliation.",
    )
    last_pull_date_time: AwareDatetime | None = Field(
        default=None,
        alias="lastPullDateTime",
        description="UTC completion time of the last successful pull recorded with --write. This is local acquisition history, not the remote modification time or proof that every local copy is current. Source-only.",
    )

    @field_validator("last_pull_date_time", mode="before")
    @classmethod
    def _pull_datetime_input(cls, value: Any) -> Any:
        if value is not None and not isinstance(value, (str, datetime)):
            raise ValueError("lastPullDateTime must be a timezone-aware datetime")
        return value

    @field_validator("last_pull_date_time")
    @classmethod
    def _pull_datetime_utc(cls, value: datetime | None) -> datetime | None:
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="before")
    @classmethod
    def _reject_links(cls, value: Any) -> Any:
        if isinstance(value, dict) and "binding" in value:
            raise ValueError(f"Use locateBy instead of binding; {_MIGRATION_HINT}")
        if isinstance(value, dict) and {"descriptor", "$ref"} & value.keys():
            raise ValueError(
                "Locations cannot contain descriptor links; use a location path"
            )
        if isinstance(value, dict):
            if {"afterPull", "after_pull", "beforePush", "before_push"} & value.keys():
                raise ValueError(
                    "Descriptor processing hooks are not supported; use explicit Python "
                    "operations for custom processing; DOCX/Markdown conversion is inferred by pull/push"
                )
        return value

    def source_locator(self) -> tuple[LocatorField, str]:
        """Return the sole authoritative locator, without provider I/O."""
        if self.service_id is not None and not self.service_id.strip():
            raise ValueError("Source serviceId must not be blank")
        values = {"path": self.path, "uri": self.uri, "serviceId": self.service_id}
        fields: list[LocatorField] = [
            key for key in _LOCATOR_FIELDS if values[key] is not None
        ]
        if self.locate_by is not None:
            field = self.locate_by
        elif len(fields) == 1:
            field = fields[0]
        elif not fields:
            raise ValueError("A source needs path, uri, or serviceId")
        else:
            raise ValueError(
                "A source with multiple locators needs locateBy; run fileroute migrate for legacy sources"
            )
        value = values[field]
        if value is None:
            raise ValueError(f"Source locateBy: {field} requires a value for {field}")
        return field, value

    def target_path(self) -> str:
        """Return the required target address."""
        if self.path is not None and self.locate_by is None and self.uri is None:
            return self.path
        return self.source_locator()[1]


def _validate_source(location: Location) -> Location:
    if "remote_path" in location.model_fields_set:
        raise ValueError(
            "Source remotePath is no longer supported; run fileroute migrate"
        )
    if location.path is not None and re.match(_URI_PATTERN, location.path):
        raise ValueError(
            "Use uri for a source URL; run fileroute migrate for legacy sources"
        )
    field, _ = location.source_locator()
    if field == "serviceId" and location.service_type is None:
        raise ValueError("A serviceId source requires serviceType")
    if location.root_id is not None and location.service_type not in (
        None,
        ServiceType.GOOGLE_DRIVE,
    ):
        raise ValueError("Source rootId is supported only for Google Drive")
    return location


def _validate_target(location: Location) -> Location:
    if location.last_pull_date_time is not None or location.discovery is not None:
        raise ValueError(
            "lastPullDateTime and discovery observations are supported only on sources"
        )
    # Accept the single URL-valued path from 0.4.1 during migration.
    if (
        location.path
        and re.match(_URI_PATTERN, location.path)
        and not location.uri
        and not location.locate_by
        and not location.service_id
    ):
        return location
    return _validate_source(location)


def _populated(field: str) -> dict[str, Any]:
    return {"required": [field], "properties": {field: {"type": "string"}}}


def _serialize_source(
    location: Location, handler: SerializerFunctionWrapHandler, info: SerializationInfo
) -> Any:
    data = handler(location)
    if "remote_path" not in location.model_fields_set:
        data.pop("remotePath" if info.by_alias else "remote_path", None)
    return data


_LOCATOR_SCHEMA: dict[str, JsonValue] = {
    "oneOf": [
        {
            "properties": {"locateBy": {"type": "null"}},
            "oneOf": [_populated(field) for field in _LOCATOR_FIELDS],
            "if": _populated("serviceId"),
            "then": _populated("serviceType"),
        },
        {
            "required": ["locateBy"],
            "oneOf": [
                {
                    "required": [field, "serviceType"]
                    if field == "serviceId"
                    else [field],
                    "properties": {
                        field: {"type": "string"},
                        "locateBy": {"const": field},
                        **(
                            {"serviceType": {"type": "string"}}
                            if field == "serviceId"
                            else {}
                        ),
                    },
                }
                for field in _LOCATOR_FIELDS
            ],
        },
    ],
    "not": {"anyOf": [{"required": [key]} for key in ("remotePath", "remote_path")]},
    "properties": {
        "path": {"not": {"pattern": _URI_PATTERN, "type": "string"}},
        "serviceId": {
            "anyOf": [{"type": "string", "pattern": r"\S"}, {"type": "null"}]
        },
    },
    "if": _populated("rootId"),
    "then": {"properties": {"serviceType": {"enum": ["GoogleDrive", None]}}},
}

_SourceLocation = Annotated[
    Location,
    AfterValidator(_validate_source),
    WrapSerializer(_serialize_source),
    Field(json_schema_extra=_LOCATOR_SCHEMA),
]
_TargetLocation = Annotated[
    Location,
    AfterValidator(_validate_target),
    WrapSerializer(_serialize_source),
    Field(
        json_schema_extra={
            "allOf": [
                {
                    "anyOf": [
                        _LOCATOR_SCHEMA,
                        {
                            "required": ["path"],
                            "properties": {
                                "path": {"type": "string", "pattern": _URI_PATTERN},
                                **{
                                    key: {"type": "null"}
                                    for key in ("uri", "serviceId", "locateBy")
                                },
                            },
                        },
                    ]
                },
                {
                    "properties": {
                        key: {"type": "null"}
                        for key in ("lastPullDateTime", "discovery")
                    }
                },
            ]
        }
    ),
]


NAME_PATTERN = r"[A-Za-z_][A-Za-z0-9_-]*"
_REGISTERED_KEYS: dict[str, JsonValue] = {
    "propertyNames": {"pattern": "^" + NAME_PATTERN + r"(?![\s\S])"}
}


def validate_name(name: object) -> str:
    """Registered names are stable map keys; titles hold display text."""
    if not isinstance(name, str) or re.fullmatch(NAME_PATTERN, name) is None:
        raise ValueError(
            f"Invalid registered name {name!r}; use {NAME_PATTERN}; put display text in title"
        )
    return name


def _validate_registered_keys(keys: Iterable[str]) -> None:
    seen: set[str] = set()
    for key in keys:
        folded = validate_name(key).casefold()
        if folded in seen:
            raise ValueError(f"Duplicate registered name: {key}")
        seen.add(folded)


_Path = TypeVar("_Path", bound=str | None)


class _Artifact(_Metadata, Generic[_Path]):
    title: str | None = Field(
        default=None,
        description="Human-readable display title. Stable selectors use the resource/catalog map key.",
        examples=["Monthly partner report"],
    )
    description: str | None = Field(
        default=None,
        description="Human-readable explanation of this artifact or catalog and its purpose.",
        examples=[
            "Report inputs and publication destinations for the monthly release."
        ],
    )
    path: _Path
    sources: dict[str, _SourceLocation] | None = Field(
        default_factory=dict,
        description="Omitted or null inherits sources. An empty mapping opts out. Upstream inputs or provenance keyed by registered names. Pull requires exactly one remote source per selected artifact.",
        examples=[
            {
                "archived_report": {
                    "uri": "s3://example-reports/monthly/report.csv",
                    "authProfile": "archive-reader",
                }
            }
        ],
        json_schema_extra=_REGISTERED_KEYS,
    )
    targets: dict[str, _TargetLocation] | None = Field(
        default=None,
        description="Publication destinations keyed by registered names. Omitted or null inherits the nearest catalog's targets; an empty mapping opts out. Explicit child targets replace inherited targets.",
        examples=[
            {},
            {
                "partner_dropoff": {
                    "uri": "https://drive.google.com/drive/folders/EXAMPLE_FOLDER",
                    "authProfile": "partner-writer",
                }
            },
        ],
        json_schema_extra=_REGISTERED_KEYS,
    )
    entity_type: EntityTypeValue | None = Field(
        default=None,
        alias="entityType",
        description="Optional artifact entity kind using OpenMetadata-style names; commonly File, Directory, or Container.",
        examples=["File", "Directory", "Container"],
    )

    @model_serializer(mode="wrap")
    def _serialize_artifact(self, handler: SerializerFunctionWrapHandler):
        """Preserve inheritance while keeping the mutable Python sources default."""
        data = handler(self)
        if not self.sources and "sources" not in self.model_fields_set:
            data.pop("sources", None)
        return data

    def effective_path(self, parent: str | None = None) -> str | None:
        """Compose an artifact path without I/O. Absolute metadata paths and URIs stand alone for template matching."""
        if self.path is None:
            return parent
        path = self.path.replace("\\", "/")
        if (
            re.match(_URI_PATTERN, path)
            or PureWindowsPath(path).drive
            or path.startswith("/")
        ):
            return path
        relative = PurePosixPath(path)
        if not parent or parent == ".":
            return str(relative)
        if relative == PurePosixPath("."):
            return parent
        return f"{parent.rstrip('/')}/{relative}"

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_fields(cls, value: Any) -> Any:
        if isinstance(value, dict):
            if "basepath" in value:
                raise ValueError("Use 'path' instead of 'basepath'")
            legacy = set(_ARTIFACT_LEGACY_FIELDS) & value.keys()
            if legacy:
                raise ValueError(
                    f"Unsupported fields {sorted(legacy)}; use keyed resources/catalogs and descriptor links; run fileroute migrate for old descriptors"
                )
        return value

    @field_validator(
        "sources", "targets", "resources", "catalogs", mode="before", check_fields=False
    )
    @classmethod
    def _require_mapping(cls, children: Any, info: ValidationInfo) -> Any:
        if info.field_name in {"sources", "targets"} and children is None:
            return children
        if not isinstance(children, dict):
            raise ValueError(
                f"{info.field_name} must be a keyed mapping; {_MIGRATION_HINT}"
            )
        _validate_registered_keys(children)
        return children


class Resource(_Artifact[str]):
    """A materialized artifact and its provenance/publication locations."""

    model_config = ConfigDict(title="Catalog resource")

    path: str = Field(
        min_length=1,
        description="Required artifact file path relative to its containing catalog. Pull materializes this file and push publishes it.",
        examples=["artifacts/monthly-report.csv"],
    )
    format: str | None = Field(
        default=None,
        description="Optional file format metadata. DOCX/Markdown transfers infer conversion from file paths and location format hints; other formats are transferred unchanged.",
        examples=["csv", "parquet", "pdf"],
    )
    path_properties: dict[str, Any] = Field(
        default_factory=dict,
        alias="pathProperties",
        description="Named values captured during source discovery or extracted from the nearest catalog resourcePathTemplate during local resolution.",
        examples=[{"surveyid": "example", "year": 2026}],
    )


class CatalogLink(_Metadata):
    """Link to a local catalog document, relative to its containing file."""

    model_config = ConfigDict(title="Local catalog link")
    descriptor: str = Field(
        min_length=1,
        description="Local YAML/JSON catalog document path, relative to the containing descriptor. URLs and URI fragments are not supported; links expand only when requested.",
        examples=["catalogs/archive.yaml"],
    )

    @field_validator("descriptor")
    @classmethod
    def _validate_descriptor(cls, value: str) -> str:
        if not value.strip() or "://" in value or "#" in value:
            raise ValueError(
                "descriptor must be a local file path without a URI fragment"
            )
        return value


def _catalog_path_input(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize a catalog's basePath input without changing the authored mapping."""
    if "basePath" not in data:
        return data
    result = data.copy()
    path = result.pop("basePath")
    if "path" in result and result["path"] != path:
        raise ValueError("basePath and path must agree when both are provided")
    result["path"] = path
    return result


def _catalog_schema(schema: dict[str, Any]) -> None:
    """Expose catalog input aliases in the closed editor schema."""
    properties = schema["properties"]
    properties["basePath"] = {
        **properties["path"],
        "description": "Catalog-only input alias for path. If both are supplied they must agree. Saved as path.",
    }
    template = (
        properties.get("resourcePathTemplate") or properties["resource_path_template"]
    )
    properties["pathTemplate"] = {
        **template,
        "description": "Input alias for resourcePathTemplate; saved using the canonical spelling.",
    }


class Catalog(_Artifact[str | None]):
    """Keyed resources and catalogs with parent-relative artifact paths.

    Map keys are registered names. A linked catalog has its own descriptor file.
    """

    model_config = ConfigDict(
        title="Fileroute catalog", json_schema_extra=_catalog_schema
    )

    path: str | None = Field(
        default=None,
        description="Directory relative to the containing catalog. Omit to inherit its directory. The root catalog is relative to the transfer working root.",
        examples=["artifacts"],
    )
    schema_uri: str | None = Field(
        default=None,
        alias="$schema",
        strict=True,
        description="Editor JSON Schema association. Preserved on save; runtime validation uses local models and never fetches this URI.",
    )
    resource_path_template: str | None = Field(
        default=None,
        alias="resourcePathTemplate",
        pattern=r"\S",
        description="Parse pattern for resource pathProperties, relative to this catalog path unless it is an absolute path or URI. Transfers do not expand it.",
        examples=["{surveyid}/{env}/v{version}/schema.json"],
    )
    profile: str = Field(
        default=CATALOG_PROFILE,
        description="Catalog metadata profile identifier. This is unrelated to authentication profiles or a location's authProfile.",
        examples=[CATALOG_PROFILE],
    )
    resources: dict[str, Resource] = Field(
        default_factory=dict,
        description="Resources keyed by stable registered names. Names form selectors such as resources.report; put display text in each resource's title.",
        examples=[{"report": {"path": "artifacts/report.csv"}}],
        json_schema_extra=_REGISTERED_KEYS,
    )
    catalogs: dict[str, Catalog | CatalogLink] = Field(
        default_factory=dict,
        description="Nested catalogs keyed by stable registered names. Each value is an inline catalog or a local descriptor link; catalog targets can be inherited by descendants.",
        examples=[{"archive": {"descriptor": "catalogs/archive.yaml"}}],
        json_schema_extra=_REGISTERED_KEYS,
    )
    # Runtime-only origins: expanded pointer -> (source file, source pointer, chain).
    _origins: dict[str, tuple[Path, str, tuple[Path, ...]]] = PrivateAttr(
        default_factory=dict
    )
    _expanded: bool = PrivateAttr(default=False)

    @model_validator(mode="before")
    @classmethod
    def _normalize_catalog_input(cls, value: Any) -> Any:
        if isinstance(value, dict):
            value = _catalog_path_input(value)
        if isinstance(value, dict) and "pipelines" in value:
            raise ValueError(
                "Catalog pipelines are not supported; compose explicit Python operations "
                "using fileroute.conversion between pull and push"
            )
        if isinstance(value, dict) and "pathTemplate" in value:
            value = dict(value)
            template = value.pop("pathTemplate")
            for spelling in ("resourcePathTemplate", "resource_path_template"):
                if spelling in value and value[spelling] != template:
                    raise ValueError(
                        f"pathTemplate and {spelling} must agree when both are provided"
                    )
            value.pop("resource_path_template", None)
            value["resourcePathTemplate"] = template
        return value

    @model_validator(mode="after")
    def _reject_name_collisions(self) -> Catalog:
        _validate_registered_keys((*self.resources, *self.catalogs))
        return self


__all__ = [
    "ServiceType",
    "Catalog",
    "Resource",
    "Location",
    "CatalogLink",
    "validate_name",
    "CATALOG_PROFILE",
    "EntityTypeValue",
    "normalize_entity_type",
]
