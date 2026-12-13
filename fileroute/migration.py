"""Explicit one-way migration of legacy descriptors.

Compatibility stays isolated here. Migration never overwrites inputs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel
from ruamel.yaml.comments import CommentedMap

from fileroute.descriptor import local_path
from fileroute.schemas import schema_url
from fileroute.models import (
    Catalog,
    CatalogLink,
    Location,
    Resource,
    ServiceType,
    _ARTIFACT_LEGACY_FIELDS,
    _DiscoveryMetadata,
    _LOCATOR_FIELDS,
    _URI_PATTERN,
    _validate_source,
    validate_name,
)
from fileroute.resolution import (
    _infer_service,
    _target_uri,
    parse_location,
    relative_path,
    source_address,
)

_LEGACY_LOCATION_FIELDS = (
    "binding",
    "descriptor",
    "$ref",
    "afterPull",
    "after_pull",
    "beforePush",
    "before_push",
)


def _rename_key(data: dict, old: str, new: str, value: Any) -> None:
    offset = list(data).index(old)
    comments = getattr(data, "ca", None)
    comment = comments.items.pop(old, None) if comments else None
    data.pop(old)
    if hasattr(data, "insert"):
        data.insert(offset, new, value)
    else:
        data[new] = value
    if comment:
        comments.items[new] = comment


def _validate_migrated_source(data: dict) -> Location:
    location = _validate_source(Location.model_validate(data))
    source_address(location)
    return location


def _migrate_source_selector(data: dict) -> None:
    """Convert a legacy selector before validating the source as a Location."""
    if "binding" in data:
        if "locateBy" in data or "locate_by" in data:
            raise ValueError("Both binding and locateBy are present; keep one selector")
        binding = data["binding"]
        if binding is None:
            data.pop("binding")
            return
        fields = binding.get("by") if isinstance(binding, dict) else None
        if (
            not isinstance(fields, list)
            or set(binding) != {"by"}
            or len(fields) != 1
            or fields[0] not in _LOCATOR_FIELDS
        ):
            raise ValueError(
                "Legacy binding.by must be a list with one of path, uri, or serviceId"
            )
        _rename_key(data, "binding", "locateBy", fields[0])
    elif "locate_by" in data:
        _rename_key(data, "locate_by", "locateBy", data["locate_by"])


def _migrate_source(data: dict, *, directory: bool) -> Location:
    for field, info in Location.model_fields.items():
        alias = info.alias
        if alias and alias != field and field in data and alias in data:
            raise ValueError(f"Both {alias} and {field} are present; keep one spelling")

    _migrate_source_selector(data)
    legacy = Location.model_validate(data)
    path = legacy.path
    by = legacy.locate_by
    if "uri" in data or path is None:
        return _validate_migrated_source(data)
    is_uri = re.match(_URI_PATTERN, path) is not None
    if not is_uri and by is not None and "remote_path" not in legacy.model_fields_set:
        return _validate_migrated_source(data)
    if by == "uri":
        raise ValueError("A source selected by uri requires a uri field")
    item_id = legacy.service_id
    if by == "path":
        if is_uri or legacy.service_type != ServiceType.GOOGLE_DRIVE:
            raise ValueError(
                "Confirm the legacy path binding and its Google Drive scope"
            )
        # A legacy Drive path binding never selected its cached ID.
        if legacy.remote_path not in (None, relative_path(path)):
            raise ValueError("Review conflicting path and remotePath")
        resolved = legacy
    elif by == "serviceId":
        if legacy.service_type not in (None, ServiceType.GOOGLE_DRIVE):
            raise ValueError(
                "Review the legacy ID binding; only Google Drive supported it"
            )
        if is_uri and not item_id:
            from fileroute.clients.googledrive import GoogleDriveClient

            if not GoogleDriveClient.recognizes_url(path):
                raise ValueError(
                    "Legacy Drive ID binding needs a file URI or serviceId"
                )
            item_id = GoogleDriveClient._extract_source_id(path, file_only=True)
        if not item_id:
            raise ValueError("Legacy ID binding is missing serviceId")
        resolved = legacy
        if resolved.service_type is None:
            resolved.service_type = ServiceType.GOOGLE_DRIVE
    else:
        resolved = parse_location(legacy)
        by = (
            "serviceId"
            if item_id and resolved.service_type is not None
            else ("uri" if is_uri else "path")
        )

    if resolved.service_type is None and (
        item_id is not None or legacy.remote_path is not None
    ):
        raise ValueError("Review a provider-less source with serviceId or remotePath")
    if resolved.service_type == ServiceType.S3:
        from fileroute.clients.s3 import _parse_s3_source_url, _s3_id, _s3_uri

        assert resolved.bucket is not None and resolved.remote_path is not None
        key = resolved.remote_path
        if item_id and _s3_id(item_id) != (resolved.bucket, key):
            raise ValueError(
                "Review legacy S3 ID and path before migration; their exact keys differ"
            )
        if is_uri:
            uri = urlsplit(path)
            if "#" in path or (uri.scheme == "s3" and "?" in path):
                raise ValueError(
                    "Review S3 URI delimiters and author the intended exact key"
                )
            if _parse_s3_source_url(path, allow_empty_key=True, legacy=True)[1] != key:
                raise ValueError(
                    "Review an S3 URI whose legacy parsing normalized its key"
                )
            try:
                modern_key = _parse_s3_source_url(path, allow_empty_key=True)[1]
            except ValueError:
                modern_key = None
            if modern_key != key:
                if uri.query:
                    raise ValueError(
                        "Review a signed or queried S3 URI before re-encoding its key"
                    )
                path = _s3_uri(resolved.bucket, key)
        elif path != key:
            raise ValueError(
                "Review an S3 scoped path whose legacy parsing normalized its key"
            )
        if directory and key and not key.endswith("/"):
            raise ValueError(
                "Review an ambiguous S3 directory locator; use a prefix ending with '/'"
            )
        if (not key or key.endswith("/")) and resolved.entity_type == "File":
            raise ValueError(
                "Legacy S3 lookup treated this locator as a directory; confirm the intended object key"
            )
    if resolved.service_type == ServiceType.SHAREPOINT and is_uri:
        scoped = resolved.drive_id or (resolved.site_id and resolved.drive)
        if by == "serviceId" and not scoped:
            raise ValueError(
                "Preserving the legacy SharePoint ID requires driveId or siteId with drive"
            )
        if by == "uri" and (resolved.drive_id or resolved.site_id):
            if not scoped or not resolved.remote_path:
                raise ValueError(
                    "Review the scoped SharePoint URL; use the intended driveId and serviceId"
                )
            by = "path"
        elif (
            by == "uri"
            and resolved.drive
            and len(urlsplit(path).path.strip("/").split("/")) == 2
        ):
            raise ValueError(
                "Review a SharePoint site URL with an explicit drive; use a library URI"
            )

    if is_uri:
        _rename_key(data, "path", "uri", path)
        if resolved.remote_path:
            for key in ("remotePath", "remote_path"):
                if key in data:
                    _rename_key(data, key, "path", resolved.remote_path)
                    break
            else:
                data["path"] = resolved.remote_path
        if by == "serviceId" or data.get("path") is not None:
            for field in ("bucket", "site", "drive"):
                value = getattr(resolved, field)
                if value is not None and data.get(field) is None:
                    data[field] = value
    for field in ("remotePath", "remote_path"):
        data.pop(field, None)
    if item_id is not None and not ("serviceId" in data or "service_id" in data):
        data["serviceId"] = item_id
    if (
        by in ("serviceId", "path")
        and resolved.service_type is not None
        and ("serviceType" not in data and "service_type" not in data)
    ):
        data["serviceType"] = resolved.service_type.value
    if data.get("locateBy") is None and (
        sum(value is not None for value in (data.get("path"), data.get("uri"), item_id))
        > 1
    ):
        data["locateBy"] = by
    return _validate_migrated_source(data)


def _field_spellings(model: type[BaseModel]) -> set[str]:
    return set(model.model_fields) | {
        field.alias for field in model.model_fields.values() if field.alias
    }


def _looks_misspelled(key: str, field: str) -> bool:
    """Recognize spelling variants and common single edits of operational fields."""
    left, right = (re.sub(r"[-_]", "", value).casefold() for value in (key, field))
    if left == right:
        return True
    if min(len(left), len(right)) < 4:
        return False
    if len(left) == len(right):
        differences = [
            i for i, (a, b) in enumerate(zip(left, right, strict=True)) if a != b
        ]
        if len(differences) == 1:
            return True
        if len(differences) == 2:
            first, second = differences
            return (
                second == first + 1
                and left[first : second + 1] == right[first : second + 1][::-1]
            )
        return False
    if len(left) > len(right):
        left, right = right, left
    return len(right) == len(left) + 1 and any(
        left == right[:i] + right[i + 1 :] for i in range(len(right))
    )


def _move_metadata(
    data: dict,
    model: type[BaseModel],
    label: str,
    *,
    legacy_fields: tuple[str, ...] = (),
) -> None:
    fields = _field_spellings(model) | set(legacy_fields)
    meta = data.get("meta", CommentedMap())
    if not isinstance(meta, dict):
        raise ValueError(f"{label}/meta: expected a JSON object")
    for key in list(data):
        if key in fields:
            continue
        if not isinstance(key, str):
            raise ValueError(f"{label}: property keys must be strings, got {key!r}")
        if not issubclass(model, _DiscoveryMetadata) and _looks_misspelled(
            key, "basepath"
        ):
            raise ValueError(f"{label}/{key}: use 'path' for the catalog directory")
        for field in sorted(fields):
            if _looks_misspelled(key, field):
                raise ValueError(
                    f"{label}/{key}: resembles descriptor field {field!r}; "
                    "correct it or move it into meta explicitly"
                )
        if key in meta:
            raise ValueError(f"{label}: {key!r} conflicts with existing meta.{key}")
        meta[key] = data.pop(key)
        if hasattr(data, "ca") and key in data.ca.items:
            meta.ca.items[key] = data.ca.items.pop(key)
        data["meta"] = meta


def _location_name(location: Location, *, source: bool) -> str | None:
    field, value = (
        location.source_locator() if source else ("path", location.target_path())
    )
    provider = location.service_type or _infer_service(value)
    if provider is not None:
        return provider.value.lower()
    if source and field == "path":
        return "local"
    return None


def _migrate_target(data: dict) -> Location:
    loc = Location.model_validate(data)
    if loc.locate_by or loc.uri:
        return loc
    if loc.path and re.match(_URI_PATTERN, loc.path):
        if loc.remote_path or loc.service_id or loc.drive_id or loc.site_id:
            raise ValueError(
                "Review the URL and cached target identity; select the intended locator explicitly"
            )
        _rename_key(data, "path", "uri", _target_uri(loc))
    elif loc.path and loc.service_id:
        if not (
            loc.service_type == ServiceType.SHAREPOINT
            and loc.drive_id
            and loc.entity_type == "Directory"
            or loc.service_type == ServiceType.GOOGLE_DRIVE
        ):
            raise ValueError(
                "Review the target path and ID; select the intended locator explicitly"
            )
        data["locateBy"] = "serviceId"
    if loc.remote_path:
        if loc.remote_path != loc.path and data.get("locateBy") != "serviceId":
            raise ValueError("Review conflicting target path and remotePath")
        data.pop("remotePath", None)
        data.pop("remote_path", None)
    return Location.model_validate(data)


def _migrate_locations(data: dict, label: str, *, directory: bool) -> None:
    for field in ("sources", "targets"):
        locations = data.get(field)
        if field not in data or locations is None:
            continue
        if not isinstance(locations, (list, dict)):
            raise ValueError(
                f"{label}/{field}: expected a keyed mapping or legacy list"
            )
        is_list = isinstance(locations, list)
        items = enumerate(locations) if is_list else locations.items()
        mapped = CommentedMap() if is_list else locations
        seen: set[str] = set()
        for key, location in items:
            selector = f"{label}/{field}/{key}"
            if not isinstance(location, dict):
                raise ValueError(f"{selector}: expected a location mapping")
            explicit = is_list and "name" in location
            name = location.pop("name") if explicit else key
            _move_metadata(
                location, Location, selector, legacy_fields=_LEGACY_LOCATION_FIELDS
            )
            if isinstance(location.get("discovery"), dict):
                _move_metadata(
                    location["discovery"], _DiscoveryMetadata, f"{selector}/discovery"
                )
            try:
                if explicit or not is_list:
                    validate_name(name)
                source = field == "sources"
                validated = (
                    _migrate_source(location, directory=directory)
                    if source
                    else _migrate_target(location)
                )
                if is_list and not explicit:
                    name = _location_name(validated, source=source)
                    if name is None:
                        raise ValueError(
                            "cannot infer a location identifier; add an explicit name to this list entry"
                        )
                if name.casefold() in seen:
                    raise ValueError(
                        f"Duplicate registered name {name!r}; give colliding locations distinct explicit names"
                    )
                seen.add(name.casefold())
            except ValueError as exc:
                raise ValueError(f"{selector}: {exc}") from exc
            if is_list:
                mapped[name] = location
                if hasattr(locations, "ca") and key in locations.ca.items:
                    mapped.ca.items[name] = locations.ca.items[key]
                if explicit and hasattr(location, "ca") and "name" in location.ca.items:
                    mapped.ca.items[name] = location.ca.items.pop("name")
        data[field] = mapped


def _keyed_document(data: dict, *, label: str = "descriptor") -> dict:
    """Convert named lists to maps; old-format handling exists only here.

    Mutates a round-trip YAML document so comments/order survive where possible.
    Missing/invalid names fail rather than silently creating public identities.
    """
    root_name = data.get("name")
    if data.get("$schema") == "fileroute-catalog":
        if "profile" in data:
            raise ValueError(f"{label}: both $schema and profile are present")
        data["profile"] = data.pop("$schema")
    if "name" in data and "title" not in data:
        _rename_key(data, "name", "title", root_name)
    elif "name" in data:
        meta = data.get("meta", CommentedMap())
        if not isinstance(meta, dict) or "name" in meta:
            raise ValueError(f"{label}: name conflicts with existing meta")
        meta["name"] = data.pop("name")
        if hasattr(data, "ca") and "name" in data.ca.items:
            meta.ca.items["name"] = data.ca.items.pop("name")
        data["meta"] = meta
    _move_metadata(
        data,
        Catalog,
        label,
        legacy_fields=(
            *_ARTIFACT_LEGACY_FIELDS,
            "basePath",
            "pathTemplate",
            "pipelines",
        ),
    )
    _migrate_locations(data, label, directory=True)
    for field in ("resources", "catalogs"):
        children = data.get(field)
        if children is None:
            continue
        if isinstance(children, list):
            mapped = CommentedMap()
            for index, child in enumerate(children):
                if not isinstance(child, dict):
                    raise ValueError(f"{label}/{field}/{index}: expected mapping")
                name_comment = getattr(child, "ca", None)
                name_comment = name_comment.items.get("name") if name_comment else None
                name = child.pop("name", None)
                try:
                    validate_name(name)
                except ValueError as exc:
                    raise ValueError(
                        f"{label}/{field}/{index}: {exc}; supply an explicit name before migrating"
                    ) from exc
                if name.casefold() in {key.casefold() for key in mapped}:
                    raise ValueError(
                        f"{label}/{field}: Duplicate registered name {name}"
                    )
                mapped[name] = child
                if hasattr(children, "ca") and index in children.ca.items:
                    mapped.ca.items[name] = children.ca.items[index]
                if name_comment:
                    mapped.ca.items[name] = name_comment
            data[field] = children = mapped
        if not isinstance(children, dict):
            raise ValueError(f"{label}/{field}: expected mapping or legacy list")
        for name, child in children.items():
            validate_name(name)
            selector = f"{label}/{field}/{name}"
            if not isinstance(child, dict):
                raise ValueError(f"{selector}: expected mapping")
            if "$ref" in child:
                if "descriptor" in child:
                    raise ValueError(f"{selector}: both $ref and descriptor")
                _rename_key(child, "$ref", "descriptor", child["$ref"])
            if data.get("sources") and child.get("sources") is None:
                if "descriptor" in child:
                    raise ValueError(
                        f"{selector}: review linked membership before inheriting a source"
                    )
                child["sources"] = CommentedMap()
            if field == "catalogs" and "descriptor" not in child:
                _keyed_document(child, label=selector)
            elif field == "resources":
                _move_metadata(
                    child, Resource, selector, legacy_fields=_ARTIFACT_LEGACY_FIELDS
                )
                _migrate_locations(child, selector, directory=False)
    return data


def migrate(
    path: Path | str,
    output: Path | str,
    *,
    dry_run: bool = False,
    input_paths: str | None = None,
) -> list[dict[str, Any]]:
    """Convert legacy locators, location lists, custom metadata and links atomically.

    Validate the whole graph before publishing a new directory. Paths and IDs
    with ambiguous legacy lookup produce an error at their physical source.
    Inputs and existing outputs are never overwritten.
    """
    import os
    import shutil
    import tempfile
    from fileroute.descriptor import _read_document, _yaml, load

    if input_paths not in (None, "working-root", "parent-relative"):
        raise ValueError("--input-paths must be working-root or parent-relative")
    source = Path(path).resolve()
    destination = Path(output).absolute()
    if destination.exists():
        raise ValueError(
            f"Output already exists: {destination}; choose a new directory"
        )
    root = source.parent
    documents = {}
    visited = set()

    def visit(target, stack, parent, parent_relative):
        target = target.resolve()
        if target in stack:
            raise ValueError(f"Cyclic catalog reference: {target}")
        if (target, parent, parent_relative) in visited:
            return
        raw = _read_document(target)
        if parent_relative is None and re.search(
            r"/v0\.4\.1(?:/|$)", str(raw.get("$schema", ""))
        ):
            parent_relative = True
        data = _keyed_document(raw, label=str(target))
        try:
            model = Catalog.model_validate(data)
        except ValueError as exc:
            raise ValueError(f"Invalid migrated descriptor '{target}': {exc}") from exc
        previous = documents.setdefault(target, data)

        def rebase(authored, base, parent_relative):
            path = authored.get("path")
            if path is None:
                return base
            path = path.replace("\\", "/")
            # Absolute paths and URIs are standalone inputs to metadata templates.
            if PureWindowsPath(path).anchor or re.match(_URI_PATTERN, path):
                return path
            if base:
                if parent_relative is None:
                    raise ValueError(
                        f"{target}: ambiguous nested path {path!r}. Specify --input-paths working-root or parent-relative"
                    )
                try:
                    relative = PurePosixPath(path).relative_to(base)
                    if ".." in relative.parts:
                        raise ValueError
                except ValueError:
                    raise ValueError(
                        f"{target}: legacy path {path!r} falls outside parent catalog {base!r}; "
                        "move the entry to a common parent before migrating"
                    ) from None
                authored["path"] = relative.as_posix()
            return path

        def links(current, authored, base, parent_relative):
            # Catalogs authored with basePath already used parent-relative paths,
            # including descendants reached through physical descriptor links.
            if "basePath" in authored:
                parent_relative = True
                if "path" in authored:
                    del authored["basePath"]  # Model validation checked agreement.
                else:
                    _rename_key(authored, "basePath", "path", authored["basePath"])
            directory = None
            if not parent_relative:
                directory = rebase(authored, base, parent_relative)
                for value in authored.get("resources", {}).values():
                    rebase(value, directory, parent_relative)
            for name, child in current.catalogs.items():
                if isinstance(child, CatalogLink):
                    linked = local_path(child.descriptor, target.parent)
                    visit(linked, (*stack, target), directory, parent_relative)
                    # Normalize symlink aliases to the one migrated physical file.
                    authored["catalogs"][name]["descriptor"] = os.path.relpath(
                        linked, target.parent
                    ).replace(os.sep, "/")
                else:
                    links(child, authored["catalogs"][name], directory, parent_relative)

        links(model, data, parent, parent_relative)
        if previous != data:
            raise ValueError(
                f"{target}: linked catalog needs different relative paths under different parents; "
                "give each parent its own descriptor before migrating"
            )
        visited.add((target, parent, parent_relative))

    visit(
        source,
        (),
        None,
        None if input_paths is None else input_paths == "parent-relative",
    )
    from fileroute.descriptor import walk

    report = [
        {
            "source": str(item),
            "output": str(destination / item.relative_to(root)),
            "directoryReview": [
                row.name_path or "$"
                for row in walk(Catalog.model_validate(data), include_self=True)
                if isinstance(row.model, Catalog)
                and row.model.path
                and not (row.model.resources or row.model.catalogs)
                and (row.model.sources or row.model.targets)
            ],
            "registeredNames": [
                row.name_path for row in walk(Catalog.model_validate(data))
            ],
            "links": [
                row.model.descriptor
                for row in walk(Catalog.model_validate(data))
                if isinstance(row.model, CatalogLink)
            ],
        }
        for item, data in documents.items()
    ]
    if dry_run:
        return report
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(
        tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent)
    )
    try:
        for target, data in documents.items():
            out = stage / target.relative_to(root)
            out.parent.mkdir(parents=True, exist_ok=True)
            data.setdefault("$schema", schema_url("catalog"))
            if out.suffix.lower() == ".json":
                out.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            else:
                with out.open("w", encoding="utf-8") as stream:
                    _yaml().dump(data, stream)
        load(stage / source.name, resolve_references=True)
        if destination.exists():
            raise ValueError(f"Output already exists: {destination}")
        stage.rename(destination)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return report


__all__ = ["migrate"]
