"""Explicit one-way migration of legacy descriptors.

Compatibility stays isolated here. Migration never overwrites inputs.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fileroute.descriptor import local_path
from fileroute.models import (
    Catalog,
    Location,
    ServiceType,
    _LOCATOR_FIELDS,
    _URI_PATTERN,
    _validate_source,
)
from fileroute.resolution import parse_location, relative_path, source_address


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


def _validate_migrated_source(data: dict) -> None:
    source_address(_validate_source(Location.model_validate(data)))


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


def _migrate_source(data: dict, *, directory: bool) -> None:
    for field, info in Location.model_fields.items():
        alias = info.alias
        if alias and alias != field and field in data and alias in data:
            raise ValueError(f"Both {alias} and {field} are present; keep one spelling")

    _migrate_source_selector(data)
    legacy = Location.model_validate(data)
    path = legacy.path
    by = legacy.locate_by
    if "uri" in data or path is None:
        _validate_migrated_source(data)
        return
    is_uri = re.match(_URI_PATTERN, path) is not None
    if not is_uri and by is not None and "remote_path" not in legacy.model_fields_set:
        _validate_migrated_source(data)
        return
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
    _validate_migrated_source(data)


def _migrate_sources(data: dict, label: str, *, directory: bool) -> None:
    sources = data.get("sources")
    if isinstance(sources, list):
        for index, source in enumerate(sources):
            selector = f"{label}/sources/{index}"
            if not isinstance(source, dict):
                raise ValueError(f"{selector}: expected a source mapping")
            try:
                _migrate_source(source, directory=directory)
            except ValueError as exc:
                raise ValueError(f"{selector}: {exc}") from exc


def _keyed_document(data: dict, *, label: str = "descriptor") -> dict:
    """Convert named lists to maps; old-format handling exists only here.

    Mutates a round-trip YAML document so comments/order survive where possible.
    Missing/invalid names fail rather than silently creating public identities.
    """
    from ruamel.yaml.comments import CommentedMap
    from fileroute.models import validate_name

    root_name = data.pop("name", None)
    if "$schema" in data:
        if "profile" in data:
            raise ValueError(f"{label}: both $schema and profile are present")
        data["profile"] = data.pop("$schema")
    if root_name and "title" not in data:
        data["title"] = root_name
    _migrate_sources(data, label, directory=True)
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
            if not isinstance(child, dict):
                raise ValueError(f"{label}/{field}/{name}: expected mapping")
            if "$ref" in child:
                if "descriptor" in child:
                    raise ValueError(
                        f"{label}/{field}/{name}: both $ref and descriptor"
                    )
                _rename_key(child, "$ref", "descriptor", child["$ref"])
            if field == "catalogs" and "descriptor" not in child:
                _keyed_document(child, label=f"{label}/catalogs/{name}")
            elif field == "resources":
                _migrate_sources(child, f"{label}/resources/{name}", directory=False)
    return data


def migrate(
    path: Path | str, output: Path | str, *, dry_run: bool = False
) -> list[dict[str, Any]]:
    """Convert legacy source locators, named lists, and links atomically.

    Validate the whole graph before publishing a new directory. Paths and IDs
    with ambiguous legacy lookup produce an error at their physical source.
    Inputs and existing outputs are never overwritten.
    """
    import os
    import shutil
    import tempfile
    from fileroute.descriptor import _read_document, _yaml, load
    from fileroute.models import CatalogLink

    source = Path(path).resolve()
    destination = Path(output).absolute()
    if destination.exists():
        raise ValueError(
            f"Output already exists: {destination}; choose a new directory"
        )
    root = source.parent
    documents = {}

    def visit(target, stack):
        target = target.resolve()
        if target in stack:
            raise ValueError(f"Cyclic catalog reference: {target}")
        if target in documents:
            return
        data = _keyed_document(_read_document(target), label=str(target))
        model = Catalog.model_validate(data)
        documents[target] = data

        def links(current, authored):
            for name, child in current.catalogs.items():
                if isinstance(child, CatalogLink):
                    linked = local_path(child.descriptor, target.parent)
                    visit(linked, (*stack, target))
                    # Normalize symlink aliases to the one migrated physical file.
                    authored["catalogs"][name]["descriptor"] = os.path.relpath(
                        linked, target.parent
                    ).replace(os.sep, "/")
                else:
                    links(child, authored["catalogs"][name])

        links(model, data)

    visit(source, ())
    from fileroute.descriptor import walk

    report = [
        {
            "source": str(item),
            "output": str(destination / item.relative_to(root)),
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
