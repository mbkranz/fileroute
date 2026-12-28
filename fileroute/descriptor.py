"""Local descriptor I/O, traversal, lookup and location resolution.

Models contain metadata only. Loading optionally expands links. Walking never
performs I/O; online location verification is explicit.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from hashlib import file_digest
from io import StringIO
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import ScalarString

from fileroute.clients import client_class_for, managed_clients
from fileroute.models import (
    _MIGRATION_HINT,
    Catalog,
    CatalogLink,
    Location,
    Resource,
    ServiceType,
    validate_name,
)
from fileroute.resolution import (
    _authored_target,
    lookup_item,
    preview_source,
    refresh_source,
    resolve_online,
    resolve_path_properties,
    source_address,
    target_address,
)
from fileroute.schemas import schema_url


def _yaml() -> YAML:
    parser = YAML(typ="rt")
    parser.preserve_quotes = True
    parser.width = 4096
    parser.indent(mapping=2, sequence=4, offset=2)
    return parser


def _container(value: object) -> object:
    if isinstance(value, dict):
        return CommentedMap()
    if isinstance(value, list):
        return CommentedSeq()
    return None


def _synchronize(authored: object, canonical: object) -> object:
    """Update matching YAML nodes in place so their comments and styles survive."""
    if isinstance(authored, dict) and isinstance(canonical, dict):
        for key in list(authored):
            if key not in canonical:
                del authored[key]
        for key, value in canonical.items():
            if key in authored:
                authored[key] = _synchronize(authored[key], value)
            else:
                authored[key] = _synchronize(_container(value), value)
        return authored
    if isinstance(authored, list) and isinstance(canonical, list):
        for index, value in enumerate(canonical):
            if index < len(authored):
                authored[index] = _synchronize(authored[index], value)
            else:
                authored.append(_synchronize(_container(value), value))
        del authored[len(canonical) :]
        return authored
    if authored == canonical and (
        type(authored) is type(canonical)
        or isinstance(authored, ScalarString)
        and isinstance(canonical, str)
    ):
        return authored
    if isinstance(authored, ScalarString) and isinstance(canonical, str):
        return type(authored)(canonical)
    return canonical


def _read_document(path: Path) -> dict:
    """Read ordinary JSON/YAML mappings; reject duplicate keys and custom tags."""

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate key: {key}")
            result[key] = value
        return result

    def check_tags(value):
        tag = str(getattr(value, "tag", ""))
        if tag not in {"", "None"} and not tag.startswith("tag:yaml.org,2002:"):
            raise ValueError(f"Unsupported YAML tag {tag}; use descriptor mappings")
        if isinstance(value, dict):
            for key, child in value.items():
                check_tags(key)
                check_tags(child)
        elif isinstance(value, list):
            for child in value:
                check_tags(child)

    try:
        content = path.read_text(encoding="utf-8")
        data = (
            json.loads(content, object_pairs_hook=unique)
            if path.suffix.lower() == ".json"
            else _yaml().load(content)
        )
        check_tags(data)
        if not isinstance(data, dict):
            raise ValueError("expected a mapping")
        return data
    except (ValueError, YAMLError) as exc:
        raise ValueError(f"Invalid descriptor '{path}': {exc}") from exc


def load(path: Path | str, *, resolve_references: bool = False) -> Catalog:
    """Load keyed YAML/JSON; optionally expand links with per-entry provenance.

    The active file stack detects cycles; reusing a file in sibling branches is
    valid. Each occurrence gets an independent model and origin chain. Expanded
    views cannot be saved: write the physical source document instead.
    """
    origins = {}

    def read(target: Path, stack: tuple[Path, ...], prefix: str) -> Catalog:
        target = target.resolve()
        if target in stack:
            raise ValueError(
                f"Cyclic catalog reference: {' -> '.join(map(str, (*stack, target)))}"
            )
        try:
            catalog = Catalog.model_validate(_read_document(target))
        except ValidationError as exc:
            hint = (
                f"\nFor legacy custom fields, {_MIGRATION_HINT} to move them into meta."
                if any(error["type"] == "extra_forbidden" for error in exc.errors())
                else ""
            )
            raise ValueError(f"Invalid descriptor '{target}': {exc}{hint}") from exc
        chain = (*stack, target)

        def visit(current: Catalog, pointer: str, source_pointer: str):
            current._expanded = resolve_references
            origins[pointer] = (target, source_pointer, chain)
            for key, child in current.resources.items():
                origins[f"{pointer}/resources/{key}"] = (
                    target,
                    f"{source_pointer}/resources/{key}",
                    chain,
                )
            for key, child in list(current.catalogs.items()):
                child_pointer = f"{pointer}/catalogs/{key}"
                local_pointer = f"{source_pointer}/catalogs/{key}"
                if isinstance(child, CatalogLink):
                    origins[child_pointer] = (target, local_pointer, chain)
                    if resolve_references:
                        current.catalogs[key] = read(
                            local_path(child.descriptor, target.parent),
                            chain,
                            child_pointer,
                        )
                else:
                    visit(child, child_pointer, local_pointer)

        visit(catalog, prefix, "")
        return catalog

    result = read(Path(path), (), "")
    result._origins = origins
    result._expanded = resolve_references
    return result


def save(catalog: Catalog, path: Path | str) -> None:
    """Atomically save canonical metadata, including authored defaults/extensions.

    Existing YAML is edited in place where practical, preserving authored
    comments, styles and ordering. Unexpanded descriptor links remain links.
    Missing root ``$schema`` associations are added for editor validation;
    existing associations are preserved. Loading never writes them.
    """
    if catalog._expanded:
        raise ValueError("Cannot save an expanded view; edit its origin descriptor")
    path = Path(path)
    catalog = catalog.model_copy(deep=True)
    # In-place edits to default mappings do not update Pydantic's fields_set.
    for row in walk(catalog, include_self=True):
        for field in (
            "meta",
            "sources",
            "targets",
            "resources",
            "catalogs",
            "path_properties",
        ):
            if getattr(row.model, field, None):
                row.model.model_fields_set.add(field)
        for locations in (
            getattr(row.model, "sources", None) or {},
            getattr(row.model, "targets", None) or {},
        ):
            for location in locations.values():
                if location.meta:
                    location.model_fields_set.add("meta")
                if location.discovery is not None and location.discovery.meta:
                    location.discovery.model_fields_set.add("meta")
    data = catalog.model_dump(mode="json", by_alias=True, exclude_unset=True)
    authored = _read_document(path) if path.exists() else CommentedMap()
    if "$schema" in authored:
        data["$schema"] = authored["$schema"]
    else:
        data.setdefault("$schema", schema_url("catalog"))
    Catalog.model_validate(data)
    if path.suffix.lower() == ".json":
        content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    else:
        parser = _yaml()
        output = StringIO()
        parser.dump(_synchronize(authored, data), output)
        content = output.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        if path.exists():
            temporary.chmod(path.stat().st_mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class EntityPath:
    """Registered identity and editable physical origin of an expanded entry."""

    name_path: str
    model: Catalog | Resource | CatalogLink
    json_pointer: str
    origin_descriptor: Path | None = None
    origin_pointer: str = ""
    reference_chain: tuple[Path, ...] = ()
    effective_path: str | None = None

    @property
    def name(self) -> str | None:
        return self.name_path.rpartition(".")[2] or None

    @property
    def json_path(self) -> str:
        return _pointer_json_path(self.json_pointer)

    @property
    def entity_type(self) -> str:
        return "resource" if isinstance(self.model, Resource) else "catalog"


def walk(catalog: Catalog, *, include_self: bool = False) -> Iterator[EntityPath]:
    """Walk keyed metadata without I/O, retaining origins from load()."""

    def row(name, model, pointer, parent_path):
        origin = catalog._origins.get(pointer, (None, pointer, ()))
        effective = (
            None
            if isinstance(model, CatalogLink)
            else model.effective_path(parent_path)
        )
        return EntityPath(name, model, pointer, *origin, effective)

    def descend(parent: Catalog, prefix: str, pointer: str, parent_path: str | None):
        for collection in ("resources", "catalogs"):
            for name, child in getattr(parent, collection).items():
                name_path = ".".join(filter(None, (prefix, name)))
                child_pointer = f"{pointer}/{collection}/{name}"
                entry = row(name_path, child, child_pointer, parent_path)
                yield entry
                if isinstance(child, Catalog):
                    yield from descend(
                        child, name_path, child_pointer, entry.effective_path
                    )

    root = row("", catalog, "", None)
    if include_self:
        yield root
    yield from descend(catalog, "", "", root.effective_path)


def find(
    catalog: Catalog,
    name: str,
    *,
    kind: type[Catalog] | type[Resource] | type[Location] | None = None,
) -> Catalog | Resource | CatalogLink | Location:
    """Find one registered name, JSON Pointer, or exact JSONPath (optional $).

    Use fileroute list for names and addresses. Only catalog/resource map keys
    and final source/target map keys are addressable.
    """
    return _match(list(walk(catalog, include_self=True)), name, kind)[1]


def _match(
    rows: list[EntityPath],
    name: str,
    kind: type[Catalog] | type[Resource] | type[Location] | None = None,
) -> tuple[EntityPath, Catalog | Resource | CatalogLink | Location, str]:
    """Keep the matched registration and location suffix even when models are shared."""
    if not name.startswith(("$", ".", "[", "/")):
        key = name.casefold()
        named = [
            row
            for row in rows
            if row.name and key in (row.name_path.casefold(), row.name.casefold())
        ]
        matches = [row for row in named if kind is None or isinstance(row.model, kind)]
        if len(matches) > 1:
            candidates = [row.name_path for row in matches]
            raise ValueError(
                f'Entity selector "{name}" is ambiguous; use a qualified name: {candidates}'
            )
        if matches:
            return matches[0], matches[0].model, ""
        structural = not named and re.match(
            r"^(?:resources|catalogs|sources|targets)(?:\.|\[)", name
        )
    else:
        structural = True
    if structural:
        pointer = name if name.startswith("/") else _json_path_pointer(name)
        for row in rows:
            if pointer == row.json_pointer and (
                kind is None or isinstance(row.model, kind)
            ):
                return row, row.model, ""
            if isinstance(row.model, CatalogLink):
                continue
            for field in ("sources", "targets"):
                for key, location in (getattr(row.model, field) or {}).items():
                    suffix = f"/{field}/{key}"
                    if pointer == row.json_pointer + suffix and (
                        kind is None or isinstance(location, kind)
                    ):
                        return row, location, suffix
    raise ValueError(f'Entity selector "{name}" was not found; use fileroute list')


# Tokenize only exact keys; validate the entity grammar separately.
_TOKEN = re.compile(
    r"\.([A-Za-z_][A-Za-z0-9_-]*)|\[('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")\]"
)


def _json_path_pointer(path: str) -> str:
    import ast

    original = path
    if not path.startswith("$"):
        path = "$" + (path if path.startswith((".", "[")) else "." + path)
    cursor, tokens = 1, []
    while cursor < len(path):
        token = _TOKEN.match(path, cursor)
        if token is None:
            raise ValueError(
                f"Unsupported JSONPath {original!r}; use exact registered keys (no indices, wildcards or filters)"
            )
        key, quoted = token.groups()
        tokens.append(ast.literal_eval(quoted) if quoted else key)
        cursor = token.end()
    if len(tokens) % 2:
        raise ValueError(
            f"Unsupported JSONPath {original!r}; select an entity or location"
        )
    for index in range(0, len(tokens), 2):
        field, key = tokens[index : index + 2]
        validate_name(key)
        if field in {"catalogs", "resources"}:
            if (
                field == "resources"
                and index + 2 < len(tokens)
                and tokens[index + 2] not in {"sources", "targets"}
            ):
                raise ValueError("Resources contain only final source/target locations")
        elif field in {"sources", "targets"}:
            if index + 2 != len(tokens):
                raise ValueError("Location must be the final step in JSONPath")
        else:
            raise ValueError(
                "JSONPath must use catalogs/resources and final sources/targets"
            )
    return "".join(
        "/" + str(key).replace("~", "~0").replace("/", "~1") for key in tokens
    )


def _pointer_json_path(pointer: str) -> str:
    parts = (
        [
            key.replace("~1", "/").replace("~0", "~")
            for key in pointer.lstrip("/").split("/")
        ]
        if pointer
        else []
    )
    result = "$"
    for key in parts:
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            result += "." + key
        else:
            result += "[" + json.dumps(key) + "]"
    return result


def local_path(path: str, root: Path, *, reject_symlinks: bool = False) -> Path:
    """Resolve a local artifact inside root; never accept URLs or escapes."""
    if "://" in path:
        raise ValueError(f"Expected a local artifact path, got {path!r}")
    root = root.resolve()
    candidate = root / path
    if reject_symlinks and any(
        p.is_symlink() for p in (candidate, *candidate.parents) if p != root
    ):
        raise ValueError(f"Refusing symlink in path: {candidate}")
    if any(parent.exists() and not parent.is_dir() for parent in candidate.parents):
        raise ValueError(f"Path parent is not a directory: {candidate}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Path is outside working directory {root}: {path}")
    return resolved


def _local_artifact_path(path: str, root: Path) -> Path:
    """Materialize only portable, relative artifact paths beneath the working root."""
    if PureWindowsPath(path).anchor or ".." in path.split("/") or "://" in path:
        raise ValueError(
            f"Expected a relative local artifact path without traversal outside its catalog: {path!r}"
        )
    return local_path(path, root, reject_symlinks=True)


def resolve(
    catalog: Catalog,
    *,
    direction: Literal["pull", "push"] | None = None,
    online: bool = False,
    profile: str | None = None,
) -> Catalog:
    """Return resolved metadata without mutating the input or authored paths.

    Offline parsing constructs no client. Online lookup verifies locations and
    enriches IDs and types, but never transfers content. References are not
    expanded or modified; resolve their documents individually for write-back.
    Online authentication uses a location's ``authProfile`` before the run's
    ``profile`` default. Offline resolution never loads profile configuration.
    """
    if direction not in {None, "pull", "push"}:
        raise ValueError("direction must be pull or push")
    result = catalog.model_copy(deep=True)
    resolve_path_properties(result)
    with managed_clients() as get_client:
        for row in walk(result, include_self=True):
            if isinstance(row.model, CatalogLink):
                continue
            if direction != "push" and row.model.sources:
                for key, location in row.model.sources.items():
                    address = source_address(location)
                    if address is None:
                        continue
                    if not online:
                        row.model.sources[key] = preview_source(location, address)
                        continue
                    service = address.service_type
                    assert service is not None
                    item = lookup_item(
                        get_client(
                            client_class_for(service), location.auth_profile or profile
                        ),
                        location,
                    )
                    row.model.sources[key] = refresh_source(
                        location, item.source_metadata(location)
                    )
            if direction != "pull" and row.model.targets:
                for key, location in row.model.targets.items():
                    authored = _authored_target(location)
                    address = target_address(authored)
                    if authored.entity_type == "Form":
                        if online:
                            raise ValueError(
                                "Use offline resolution and explicit form creation clients"
                            )
                        continue
                    if online:
                        assert address.service_type is not None
                        row.model.targets[key] = resolve_online(
                            location,
                            get_client(
                                client_class_for(address.service_type),
                                location.auth_profile or profile,
                            ),
                        )
                    else:
                        row.model.targets[key] = preview_source(authored, address)
    return result


@dataclass(frozen=True)
class Counterpart:
    """An authored location, its scope and its parsed address for offline planning."""

    location: Location
    owner: str
    relative: str | None
    boundaries: tuple[Location, ...]
    address: Location | None = dataclass_field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict:
        return {
            "location": self.location.model_dump(
                mode="json", by_alias=True, exclude_unset=True
            ),
            "declaredAt": self.owner or "$",
            "relativePath": self.relative,
            "scopeVerification": "requires provider lookup"
            if self.boundaries or self.relative
            else None,
        }


def counterparts(
    catalog: Catalog, row: EntityPath, direction: Literal["pull", "push"]
) -> dict[str, Counterpart]:
    """Resolve named membership for one row, retaining enclosing scopes across opt-outs."""
    field = {"pull": "sources", "push": "targets"}[direction]
    roots: dict[str, tuple[Location, ...]] = {}
    selected = {}
    for ancestor in walk(catalog, include_self=True):
        if (
            ancestor.json_pointer != row.json_pointer
            and not row.json_pointer.startswith(ancestor.json_pointer + "/")
        ):
            continue
        node = ancestor.model
        if isinstance(node, CatalogLink):
            continue
        mapping = getattr(node, field)
        if mapping is None or (not mapping and field not in node.model_fields_set):
            continue
        selected = {}
        collection = isinstance(node, Catalog)
        next_roots = {}
        for key, loc in mapping.items():
            address = (
                target_address(loc) if direction == "push" else source_address(loc)
            )
            if address is None and collection:
                continue
            if roots and (key not in roots or address is None):
                raise ValueError(
                    f"{ancestor.name_path}: {field}.{key} is outside the enclosing named collection"
                )
            enclosing = roots.get(key, ())
            for boundary in enclosing:
                scope = (
                    target_address(boundary)
                    if direction == "push"
                    else source_address(boundary)
                )
                assert address is not None and scope is not None
                if address.service_type != scope.service_type:
                    raise ValueError(
                        f"{key}: provider differs from enclosing collection"
                    )
                if (
                    address.drive_id
                    and scope.drive_id
                    and address.drive_id != scope.drive_id
                ):
                    raise ValueError(f"{key}: drive differs from enclosing collection")
                if address.service_type == ServiceType.S3 and (
                    address.bucket != scope.bucket
                    or not (address.remote_path or "").startswith(
                        (scope.remote_path.rstrip("/") + "/")
                        if scope.remote_path
                        else ""
                    )
                ):
                    raise ValueError(f"{key}: S3 key is outside collection prefix")
            if collection and address and address.entity_type == "File":
                raise ValueError(f"{key}: catalog locations must identify folders")
            if collection:
                next_roots[key] = (*enclosing, loc)
            selected[key] = (ancestor, loc, enclosing, address)
        if next_roots:
            roots = next_roots
    result = {}
    for key, (owner, loc, enclosing, address) in selected.items():
        rel = None
        if isinstance(row.model, Resource) and isinstance(owner.model, Catalog):
            if loc.resource_path_template:
                raise ValueError(
                    f"{owner.name_path or 'root'}: run fileroute discover before pulling a templated source"
                )
            base = PurePosixPath(owner.effective_path or ".")
            assert row.effective_path is not None
            child = PurePosixPath(row.effective_path)
            if (
                ".." in child.parts
                or child.is_absolute()
                or not child.is_relative_to(base)
            ):
                raise ValueError("Resource path escapes the declaring catalog")
            relative = child.relative_to(base)
            if (
                loc.format
                and relative.suffix.lower() in {".md", ".docx"}
                and loc.format.lower() in {"md", "docx"}
            ):
                relative = relative.with_suffix("." + loc.format.lower())
            rel = relative.as_posix()
        result[key] = Counterpart(loc, owner.name_path, rel, enclosing, address)
    return result


@dataclass(frozen=True)
class Selection:
    """One selected entity/location and its physical source address."""

    model: Catalog | Resource | CatalogLink | Location
    entry: EntityPath
    origin_pointer: str
    effective_targets: dict[str, Location] = dataclass_field(default_factory=dict)
    requested_selector: str = "$"
    sources: dict[str, Counterpart] = dataclass_field(default_factory=dict)
    targets: dict[str, Counterpart] = dataclass_field(default_factory=dict)

    @property
    def effective_path(self) -> str | None:
        """Composed artifact path, including the selected entry's catalog ancestors."""
        return None if isinstance(self.model, Location) else self.entry.effective_path

    def as_dict(self) -> dict:
        entity = self.model
        return {
            "selector": self.requested_selector,
            "name": self.entry.name if not isinstance(entity, Location) else None,
            "qualifiedName": self.entry.name_path,
            "kind": "location"
            if isinstance(entity, Location)
            else self.entry.entity_type,
            "originDescriptor": str(self.entry.origin_descriptor)
            if self.entry.origin_descriptor
            else None,
            "originSelector": _pointer_json_path(self.origin_pointer),
            "referenceChain": [str(path) for path in self.entry.reference_chain],
            "artifactPath": getattr(entity, "path", None)
            if not isinstance(entity, Location)
            else None,
            "effectivePath": self.effective_path,
            "referenceDescriptor": (
                str(self.entry.origin_descriptor)
                if not self.entry.origin_pointer and len(self.entry.reference_chain) > 1
                else getattr(entity, "descriptor", None)
            ),
            "entity": entity.model_dump(mode="json", by_alias=True, exclude_unset=True),
            "sourceCounterparts": {
                key: route.as_dict() for key, route in self.sources.items()
            },
            "targetCounterparts": {
                key: route.as_dict() for key, route in self.targets.items()
            },
            "effectiveTargets": {
                key: item.model_dump(mode="json", by_alias=True, exclude_unset=True)
                for key, item in self.effective_targets.items()
            },
        }


def select(catalog: Catalog, selector: str) -> Selection:
    """Select a node with origin and inherited target context; never perform I/O."""
    row, selected, suffix = _match(list(walk(catalog, include_self=True)), selector)
    pointer = row.origin_pointer + suffix
    sources, targets = (
        ({}, {})
        if isinstance(selected, Location)
        else (counterparts(catalog, row, "pull"), counterparts(catalog, row, "push"))
    )
    return Selection(
        selected,
        row,
        pointer,
        {key: route.location for key, route in targets.items()},
        selector,
        sources,
        targets,
    )


def resolve_selection(
    path: Path | str,
    selector: str,
    *,
    online: bool = False,
    write: bool = False,
    profile: str | None = None,
) -> Selection:
    """Resolve one selected scope; optional writes affect its origin file only.

    Inherited targets are reported but never materialized onto the child. A
    catalog write resolves only its authored document, preserving nested links.
    """
    from dataclasses import replace

    expanded = load(path, resolve_references=True)
    selection = select(expanded, selector)
    source = selection.entry.origin_descriptor
    assert source is not None

    def enrich(model):
        # Selection must retain the nearest declaring ancestor's template/base,
        # while provider resolution remains bounded to the selected scope.
        wrapper = Catalog()
        container = wrapper
        pointer = ""
        for row in walk(expanded, include_self=True):
            if (
                isinstance(row.model, Catalog)
                and row.json_pointer != selection.entry.json_pointer
                and selection.entry.json_pointer.startswith(row.json_pointer + "/")
            ):
                ancestor = Catalog(
                    path=row.model.path,
                    resourcePathTemplate=row.model.resource_path_template,
                )
                container.catalogs["scope"] = ancestor
                container = ancestor
                pointer += "/catalogs/scope"
        if isinstance(model, (Catalog, Resource)) and model.targets is None:
            wrapper.targets = selection.effective_targets
        if isinstance(model, Catalog):
            container.catalogs["selected"] = model
            pointer += "/catalogs/selected"
        elif isinstance(model, Resource):
            container.resources["selected"] = model
            pointer += "/resources/selected"
        elif isinstance(model, Location):
            field, key = selection.origin_pointer.rsplit("/", 2)[-2:]
            owner = selection.entry.model
            if field == "sources" and isinstance(owner, Resource):
                # Keep the source attached to a resource during validation.
                source_catalog = Catalog(
                    resources={
                        "selected": Resource(path=owner.path, sources={key: model})
                    }
                )
                sources = (
                    resolve(
                        source_catalog, direction="pull", online=online, profile=profile
                    )
                    .resources["selected"]
                    .sources
                )
                assert sources
                resolved = sources[key]
            else:
                resolved = getattr(
                    resolve(
                        Catalog.model_validate({field: {key: model}}),
                        online=online,
                        profile=profile,
                    ),
                    field,
                )[key]
            return resolved, {}
        else:
            return model, {}
        resolved_wrapper = resolve(wrapper, online=online, profile=profile)
        resolved = find(resolved_wrapper, pointer)
        assert isinstance(resolved, (Resource, Catalog))
        effective = (
            resolved.targets
            if resolved.targets is not None
            else resolved_wrapper.targets or {}
        )
        return resolved, effective

    resolved, effective = enrich(selection.model)
    if write:
        document = load(source)
        raw_selector = selection.origin_pointer or "$"
        raw_model = find(document, raw_selector)
        updated = resolved
        if isinstance(raw_model, Catalog):
            # Reuse verified metadata but keep the physical document's links.
            updated = raw_model.model_copy(deep=True)
            assert isinstance(resolved, Catalog)
            for row in walk(updated, include_self=True):
                if isinstance(row.model, CatalogLink):
                    continue
                enriched = find(resolved, row.json_pointer or "$")
                for field in ("sources", "targets"):
                    if field in row.model.model_fields_set:
                        setattr(row.model, field, getattr(enriched, field))
                if (
                    isinstance(row.model, Resource)
                    and isinstance(enriched, Resource)
                    and "path_properties" in enriched.model_fields_set
                ):
                    row.model.path_properties = enriched.path_properties
        if not selection.origin_pointer:
            assert isinstance(updated, Catalog)
            document = updated
        else:
            parts = selection.origin_pointer.strip("/").split("/")
            parent = document
            for field, key in zip(parts[:-2:2], parts[1:-2:2]):
                parent = getattr(parent, field)[key]
            field, key = parts[-2:]
            collection = getattr(parent, field)
            collection[key] = updated
        save(document, source)
    return replace(selection, model=resolved, effective_targets=dict(effective))


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


__all__ = [
    "load",
    "save",
    "walk",
    "counterparts",
    "Counterpart",
    "find",
    "resolve",
    "EntityPath",
    "Selection",
    "select",
    "resolve_selection",
    "local_path",
]
