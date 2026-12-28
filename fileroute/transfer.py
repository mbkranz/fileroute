"""Plan resolved metadata offline, then execute through provider clients.

Plans are concrete in-memory transfer entries. They are not persisted lockfiles:
remote permissions and directory contents are checked during execution.
"""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Literal
from urllib.parse import quote, unquote, urlparse
from uuid import uuid4

from pydantic import ConfigDict

from fileroute.clients import ClientResolver, client_class_for, managed_clients
from fileroute.clients._publication import BoundUpload, Publisher
from fileroute.clients.base import BaseClient
from fileroute.conversion import (
    ConversionResult,
    DocxToMarkdownRequest,
    MarkdownToDocxRequest,
    docx_to_markdown,
    markdown_to_docx,
)
from fileroute.descriptor import (
    Counterpart,
    EntityPath,
    _file_sha256,
    _local_artifact_path,
    _match,
    counterparts,
    find,
    load,
    local_path,
    save,
    walk,
)
from fileroute.item import ServiceItem
from fileroute.models import Catalog, CatalogLink, Location, Resource, ServiceType
from fileroute.resolution import (
    ResolvedLocation,
    check_source_boundaries,
    destination_key,
    lookup_item,
    refresh_source,
    source_address,
)

DocumentConversion = Literal["docx-to-md", "md-to-docx"]


def _document_format(path: str | Path, declared: str | None = None) -> str | None:
    """Recognize only the built-in document pair, without opening files or URLs."""
    value = declared or Path(unquote(urlparse(str(path)).path)).suffix
    return {"docx": "docx", "md": "md", "markdown": "md"}.get(value.lower().lstrip("."))


def _location_format(location: Location | None, path: str) -> str | None:
    if location is None:
        return _document_format(path)
    return _document_format(location.remote_path or "", location.format) or (
        _document_format(path) if location.format is None else None
    )


def _source_format(location: Location, address: Location) -> str | None:
    """Infer from the execution address, not displayed companion locators."""
    if location.format:
        return _document_format("", location.format)
    if address.remote_path:
        suffix = Path(address.remote_path).suffix
        return _document_format("", suffix)
    field, locator = location.source_locator()
    return _document_format(locator) if field == "uri" else None


def _document_conversion(
    source: str | None, output: str | None, *, direction: Literal["pull", "push"]
) -> DocumentConversion | None:
    if (direction == "pull" and source == "md" and output == "docx") or (
        direction == "push" and source == "docx" and output == "md"
    ):
        raise ValueError(
            "Automatic document transfers use DOCX sources/targets and a Markdown local path. "
            "Remote Markdown review bundles require their retained files as well; "
            "use a Markdown local path for this round trip."
        )
    if source == "docx" and output == "md":
        return "docx-to-md"
    if source == "md" and output == "docx":
        return "md-to-docx"
    return None


def _convert(
    source: Path, output: Path, conversion: DocumentConversion
) -> ConversionResult:
    """Adapt the two document operations; this is not a configurable task runner."""
    if conversion == "docx-to-md":
        return docx_to_markdown(DocxToMarkdownRequest(source=source, output=output))
    return markdown_to_docx(MarkdownToDocxRequest(source=source, output=output))


@dataclass(frozen=True)
class PullReceipt:
    """Observed input and output of one pull; absent metadata stays unknown.

    ``raw_source`` is an original retained download. Receipts describe local execution, not a provider acceptance decision.
    A failed operation saves its receipt before propagating its exception.
    ``completed_at`` is UTC acquisition completion, after conversion and hashing.
    ``metadata_error`` reports descriptor persistence separately: a complete
    acquisition stays complete even if its metadata could not be saved.
    """

    resource: str | None
    outcome: Literal["complete", "failed"]
    stage: str
    source_url: str | None
    source_id: str | None
    source_version: str | None
    source_sha256: str | None
    raw_source: Path | None
    output: Path
    output_sha256: str | None = None
    error: str | None = None
    report: Path | None = None
    conversion: DocumentConversion | None = None
    unsupported: tuple[str, ...] = ()
    source_path: str | None = None
    source_scope: dict[str, str] = field(default_factory=dict)
    completed_at: str | None = None
    metadata_written: bool = False
    metadata_error: str | None = None


@dataclass(frozen=True)
class PushReceipt:
    """One independently prepared publication and its truthful effect status."""

    resource: str | None
    outcome: Literal["prepared", "complete", "failed", "unknown"]
    stage: str
    input: Path
    input_sha256: str | None
    output: Path
    output_sha256: str | None
    destination: str
    error: str | None = None
    report: Path | None = None
    conversion: DocumentConversion | None = None


def _report(receipt: PullReceipt | PushReceipt) -> None:
    if receipt.report is not None:
        receipt.report.parent.mkdir(parents=True, exist_ok=True)
        receipt.report.write_text(
            json.dumps(asdict(receipt), default=str, indent=2) + "\n", encoding="utf-8"
        )


def _run_directory(run_dir: Path | None, action: str) -> Path | None:
    if run_dir is None:
        return None
    result = run_dir.resolve() / f"{action}-{uuid4().hex}"
    result.mkdir(parents=True)
    return result


def _promote(source: Path, target: Path, root: Path) -> None:
    """Atomically replace one local artifact after a completed download."""
    target = local_path(str(target), root, reject_symlinks=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=target.parent, prefix=".fileroute-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            with source.open("rb") as original:
                shutil.copyfileobj(original, stream)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _catalog(descriptor: Path | Catalog) -> Catalog:
    if isinstance(descriptor, Catalog):
        return descriptor
    return load(descriptor, resolve_references=True)


def _scope(
    document: Catalog, selector: str | None, recursive: bool
) -> tuple[EntityPath | None, list[EntityPath]]:
    """Select the registered subtree once for either transfer direction."""
    rows = list(walk(document, include_self=True))
    if any(isinstance(row.model, CatalogLink) for row in rows):
        raise ValueError(
            "Load linked catalogs with resolve_references=True before planning"
        )
    selected = None
    if selector is not None:
        selected, model, _ = _match(rows, selector)
        if isinstance(model, Location):
            raise ValueError(
                "Transfers select a resource or catalog, not a location; select its owning resource or catalog"
            )
        prefix = selected.json_pointer + "/"
        rows = [
            row
            for row in rows
            if row is selected or row.json_pointer.startswith(prefix)
        ]
    if recursive:
        _recursive_scope(selected.model if selected else None)
    return selected, rows


def _recursive_scope(selected: Catalog | Resource | CatalogLink | None) -> None:
    if (
        not isinstance(selected, Catalog)
        or not selected.path
        or selected.catalogs
        or selected.resources
        or any(
            source.resource_path_template
            for source in (selected.sources or {}).values()
        )
    ):
        raise ValueError(
            "Recursive transfer requires --select for one registered empty catalog with an explicit directory and no discovery source"
        )


@dataclass(frozen=True)
class PullEntry:
    local: Path
    remote: str
    service_type: ServiceType
    directory: bool = False
    location: Location | None = field(default=None, compare=False, repr=False)
    root: Path | None = None
    resource: str | None = None
    conversion: DocumentConversion | None = None
    origin_descriptor: Path | None = None
    source_pointer: str | None = None
    reference_chain: tuple[Path, ...] = ()
    route: Counterpart | None = field(default=None, compare=False, repr=False)


def plan_pull(
    descriptor: Path | Catalog,
    *,
    root: Path | None = None,
    selector: str | None = None,
    recursive: bool = False,
) -> tuple[PullEntry, ...]:
    """Plan remote sources to local paths, offline.

    Pass a descriptor path or a Catalog with links expanded. Only entries
    with a recorded descriptor origin can persist source metadata.
    Multiple sources can describe a transformation; Fileroute cannot reproduce
    that transformation and refuses to choose one. Local provenance is likewise
    not a download instruction. Targets are never used for retrieval.
    """
    root = (root or Path.cwd()).resolve()
    document = _catalog(descriptor)
    selected, rows = _scope(document, selector, recursive)
    descriptors = {
        row.origin_descriptor
        for row in walk(document, include_self=True)
        if row.origin_descriptor is not None
    }
    entries = []
    for row in rows:
        entity = row.model
        if not isinstance(entity, Resource) and not (recursive and row is selected):
            if (
                isinstance(entity, Catalog)
                and not entity.resources
                and not entity.catalogs
                and any(
                    s.resource_path_template for s in (entity.sources or {}).values()
                )
            ):
                raise ValueError(
                    "run fileroute discover before pulling a templated source"
                )
            continue
        routes = counterparts(document, row, "pull")
        if not routes:
            continue
        if recursive and (
            not isinstance(entity, Catalog)
            or not entity.sources
            or any(route.owner != row.name_path for route in routes.values())
        ):
            raise ValueError("Recursive pull requires a source on the selected catalog")
        if len(routes) != 1:
            raise ValueError(
                f"{row.name_path or 'root'}: pull requires exactly one source; build derived artifacts separately"
            )
        if row.effective_path is None:
            raise ValueError(
                f"{row.name_path or 'root'}: set path for the local artifact before pulling"
            )
        ((source_name, route),) = routes.items()
        source = route.location
        field, locator = source.source_locator()
        address = route.address
        if address is None or address.service_type is None:
            raise ValueError(
                f"Source {field} {locator!r} is not a supported provider address; provenance alone cannot be pulled"
            )
        service = address.service_type
        local = _local_artifact_path(row.effective_path, root)
        directory = isinstance(entity, Catalog)
        if any(
            local == path
            or (directory and path.is_relative_to(local))
            or (local.exists() and local.samefile(path))
            for path in descriptors
        ):
            raise ValueError("Pull output overlaps a descriptor")
        for previous in entries:
            if (
                local == previous.local
                or previous.local.is_relative_to(local)
                or local.is_relative_to(previous.local)
            ):
                raise ValueError(
                    f"Overlapping pull destinations: {previous.local} and {local}"
                )
        if local.exists() and local.is_dir() != directory:
            raise ValueError(
                f"Pull destination has the wrong file/directory type: {local}"
            )
        entries.append(
            PullEntry(
                local,
                f"{locator} :: {route.relative}" if route.relative else locator,
                service,
                directory,
                source,
                root=root,
                resource=row.name_path or "root",
                conversion=(
                    _document_conversion(
                        _source_format(source, address),
                        _document_format(local),
                        direction="pull",
                    )
                    if not directory
                    else None
                ),
                origin_descriptor=row.origin_descriptor,
                source_pointer=None
                if route.relative
                else f"{row.origin_pointer}/sources/{source_name}",
                route=route,
                reference_chain=row.reference_chain,
            )
        )
    if not entries:
        raise ValueError(
            f"Pull needs at least one artifact with a remote source{f' in {selector!r}' if selector else ''}"
        )
    return tuple(entries)


def _source_name(item: Any, entry: PullEntry) -> str:
    name = str(getattr(item, "name", None) or entry.local.name)
    if (
        name in {".", ".."}
        or PureWindowsPath(name).drive
        or any(char in name for char in ("/", "\\", "\0"))
    ):
        raise ValueError(f"Unsafe downloaded filename: {name!r}")
    mime = getattr(item, "mime_type", None)
    # Google Workspace downloads are exported using the provider's default
    # export format; displayed extensions do not determine the exported bytes.
    exported_mime = (
        client_class_for(entry.service_type).export_formats.get(mime) if mime else None
    )
    extension = (
        mimetypes.guess_extension(exported_mime)
        if exported_mime
        else (mimetypes.guess_extension(mime) if mime else None)
    )
    if exported_mime and extension and Path(name).suffix.lower() != extension:
        name += extension
    elif extension and not Path(name).suffix:
        name += extension
    return name


def _pull_conversion(
    item: Any, target: Path, entry: PullEntry
) -> DocumentConversion | None:
    if entry.directory:
        return None
    mime = getattr(item, "mime_type", None)
    exported = (
        client_class_for(entry.service_type).export_formats.get(mime, mime)
        if mime
        else None
    )
    extension = mimetypes.guess_extension(exported) if exported else None
    address = source_address(entry.location) if entry.location is not None else None
    source_format = (
        (_document_format("source" + extension) if extension else None)
        or (
            _document_format("", entry.location.format)
            if entry.location is not None and entry.location.format
            else None
        )
        or _document_format(_source_name(item, entry))
        or (
            _source_format(entry.location, address)
            if entry.location is not None and address is not None
            else _document_format(entry.remote)
            if entry.location is None
            else None
        )
    )
    return _document_conversion(
        source_format, _document_format(target), direction="pull"
    )


def _source_id(item: Any) -> str | None:
    identifier = getattr(item, "id", None)
    return str(identifier) if identifier is not None else None


def _pull_item(client: BaseClient, entry: PullEntry) -> ServiceItem:
    if entry.location is None:
        return client.get_by_url(entry.remote)
    item = lookup_item(client, entry.location)
    if entry.route:
        check_source_boundaries(client, item, entry.route.boundaries)
        if entry.route.relative:
            root = item
            item = root.get_path(entry.route.relative)
            item.require_descendant_of(root)
    return item


def _source_version(item: Any) -> str | None:
    version = getattr(item, "version", None)
    return str(version) if version is not None else None


def _write_pull_source(
    entry: PullEntry, observed: ResolvedLocation | None, completed_at: str
) -> None:
    """Refresh one physical source from acquisition, never from another lookup."""
    if entry.origin_descriptor is None or entry.source_pointer is None:
        raise ValueError("Pull --write requires an origin from plan_pull")
    if entry.location is None or observed is None:
        raise ValueError("Provider returned no source observations to save")
    document = load(entry.origin_descriptor)
    parent_pointer, _, name = entry.source_pointer.rpartition("/sources/")
    parent = find(document, parent_pointer or "$")
    sources = parent.sources if isinstance(parent, (Catalog, Resource)) else None
    if not sources or name not in sources:
        raise ValueError(f"Pulled source no longer exists: {entry.source_pointer}")
    source = sources[name]
    expected = source_address(entry.location)
    current = source_address(source)
    # Companion observations may change; the authored binding and auth must not.
    if (
        source.source_locator() != entry.location.source_locator()
        or source.auth_profile != entry.location.auth_profile
        or current is None
        or expected is None
        or current.model_dump(exclude={"entity_type"})
        != expected.model_dump(exclude={"entity_type"})
    ):
        raise ValueError(
            f"Pulled source binding changed during acquisition: {entry.source_pointer}"
        )
    updated = refresh_source(source, observed)
    updated.last_pull_date_time = datetime.fromisoformat(
        completed_at.replace("Z", "+00:00")
    )
    sources[name] = updated
    save(document, entry.origin_descriptor)


def pull(
    entries: tuple[PullEntry, ...],
    *,
    profile: str | None = None,
    run_dir: Path | None = None,
    write: bool = False,
) -> tuple[PullReceipt, ...]:
    """Download planned files after resolving paths and selected credentials.

    A location's ``authProfile`` overrides the run's ``profile`` default. An
    unnamed location/run retains the provider's legacy credential discovery.
    Profile selection is deferred until execution; planning remains offline.
    A DOCX source and Markdown local path select the built-in review conversion.
    Provider export metadata can resolve source formats hidden by opaque URLs.
    An explicit ``run_dir`` also retains raw downloads and receipts.
    ``write`` persists observed source metadata and ``lastPullDateTime`` to the
    origins recorded by ``plan_pull``. It never switches the source's locator.
    Each source is saved only after all its files succeed; earlier successful
    sources stay saved if a later acquisition fails. Empty directories count as
    successful acquisitions. Persistence failures are returned in complete
    receipts' ``metadata_error`` fields without stopping other downloads.
    """
    if not entries:
        return ()
    if write and any(
        entry.origin_descriptor is None or entry.source_pointer is None
        for entry in entries
    ):
        raise ValueError(
            "Pull --write requires entries created by plan_pull with explicit per-resource sources; use receipts for inherited sources"
        )
    descriptors = {
        path
        for entry in entries
        for path in (
            *entry.reference_chain,
            *((entry.origin_descriptor,) if entry.origin_descriptor else ()),
        )
    }
    if any(
        entry.local == path or (entry.directory and path.is_relative_to(entry.local))
        for entry in entries
        for path in descriptors
    ):
        raise ValueError("Pull output overlaps a descriptor")
    execution = _run_directory(run_dir, "pull")
    receipts = []
    with managed_clients() as get_client, ExitStack() as staging:
        files = []
        observations: dict[PullEntry, ResolvedLocation | None] = {}
        destinations = set()
        # Authenticate the full batch before reading any source.
        sources = []
        for entry in entries:
            name = (entry.location.auth_profile if entry.location else None) or profile
            sources.append((
                entry,
                get_client(client_class_for(entry.service_type), name),
            ))
        for entry, client in sources:
            item = _pull_item(client, entry)
            if item.is_directory != entry.directory:
                raise ValueError(
                    f"Source has the wrong file/directory type: {entry.remote}"
                )
            if entry.directory:
                if write:
                    observations[entry] = (
                        item.source_metadata(entry.location)
                        if isinstance(item, ServiceItem)
                        else None
                    )
                start = len(files)
                for child in item.iter_files():
                    # Provider paths include the remote root; strip exactly that prefix.
                    relative = Path(child.path).relative_to(Path(item.path))
                    target = local_path(
                        str(relative), entry.local, reject_symlinks=True
                    )
                    files.append((child, target, entry, None, client))
                if len(files) == start:
                    files.append((item, entry.local, entry, None, client))
            else:
                files.append((
                    item,
                    local_path(
                        str(entry.local), entry.local.parent, reject_symlinks=True
                    ),
                    entry,
                    _pull_conversion(item, entry.local, entry),
                    client,
                ))
        for item, target, entry, conversion, _ in files:
            if target in destinations or (
                target.exists() and target.is_dir() != item.is_directory
            ):
                raise ValueError(f"Conflicting pull destination: {target}")
            destinations.add(target)
            if target in descriptors:
                raise ValueError(f"Pull output would overwrite a descriptor: {target}")
        for target in destinations:
            if any(parent in destinations for parent in target.parents):
                raise ValueError(f"File and directory destinations overlap: {target}")
        for _, target, _, conversion, _ in files:
            if conversion == "docx-to-md":
                bundle = target.parent / f"{target.stem}.assets"
                if any(
                    path == bundle or path.is_relative_to(bundle)
                    for path in destinations
                ):
                    raise ValueError(
                        f"Pull destination overlaps retained review assets: {bundle}"
                    )
        remaining = Counter(entry for _, _, entry, _, _ in files)
        receipt_indices: dict[PullEntry, list[int]] = {}
        for index, (item, target, entry, conversion, reader) in enumerate(files):
            directory = execution / f"{index:04d}" if execution is not None else None
            source = entry.location if not entry.directory else None
            observed = (
                item.source_metadata(source) if isinstance(item, ServiceItem) else None
            )
            if not entry.directory:
                observations[entry] = observed
            uri = (
                observed.uri
                if observed is not None
                else getattr(item, "source_url", None)
            )
            if uri is None and (
                entry.location is None
                or (source is not None and source.source_locator()[0] == "uri")
            ):
                uri = entry.remote
            receipt = PullReceipt(
                resource=entry.resource,
                outcome="failed",
                stage="download",
                source_url=uri,
                source_id=_source_id(item),
                source_version=_source_version(item),
                source_sha256=None,
                raw_source=None,
                output=target,
                report=directory / "receipt.json" if directory else None,
                conversion=conversion,
                source_path=observed.remote_path if observed is not None else None,
                source_scope=observed.context if observed is not None else {},
            )
            try:
                if entry.directory and item.is_directory:
                    target.mkdir(parents=True, exist_ok=True)
                elif (
                    directory is None
                    and conversion is None
                    and receipt.source_version is None
                ):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    item.download(target)
                else:
                    work = directory or Path(
                        staging.enter_context(
                            TemporaryDirectory(prefix="fileroute-pull-")
                        )
                    )
                    raw = work / "raw" / _source_name(item, entry)
                    if conversion:
                        raw = raw.with_suffix(
                            ".docx" if conversion == "docx-to-md" else ".md"
                        )
                    raw.parent.mkdir(parents=True)
                    receipt = replace(receipt, raw_source=raw)
                    item.download(raw)
                    if receipt.source_version is not None:
                        if entry.directory:
                            fresh = reader.get_by_url(item.source_url)
                        else:
                            fresh = _pull_item(reader, entry)
                        if (
                            _source_id(fresh) != receipt.source_id
                            or _source_version(fresh) != receipt.source_version
                        ):
                            raise ValueError("Source changed during download")
                    digest = _file_sha256(raw)
                    receipt = replace(
                        receipt, raw_source=raw, source_sha256=digest, stage="promote"
                    )
                    if conversion:
                        receipt = replace(receipt, stage="convert")
                        converted = _convert(raw, target, conversion)
                        receipt = replace(
                            receipt,
                            raw_source=(
                                raw
                                if directory
                                else converted.assets / "original.docx"
                                if converted.assets
                                else None
                            ),
                            unsupported=tuple(converted.unsupported),
                        )
                    else:
                        _promote(raw, target, entry.root or target.parent)
                        if directory is None:
                            receipt = replace(receipt, raw_source=None)
                receipt = replace(
                    receipt,
                    outcome="complete",
                    stage="complete",
                    output_sha256=_file_sha256(target) if target.is_file() else None,
                    completed_at=datetime
                    .now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                )
            except Exception as exc:
                _report(replace(receipt, error=str(exc)))
                raise
            receipts.append(receipt)
            receipt_indices.setdefault(entry, []).append(len(receipts) - 1)
            remaining[entry] -= 1
            if write and remaining[entry] == 0:
                assert receipt.completed_at is not None
                error = None
                try:
                    _write_pull_source(entry, observations[entry], receipt.completed_at)
                except (OSError, ValueError) as exc:
                    error = (
                        f"Downloaded {entry.local}, but could not save source metadata "
                        f"to {entry.origin_descriptor}: {exc}"
                    )
                for receipt_index in receipt_indices[entry]:
                    receipts[receipt_index] = replace(
                        receipts[receipt_index],
                        metadata_written=error is None,
                        metadata_error=error,
                    )
                    _report(receipts[receipt_index])
            else:
                _report(receipt)
    return tuple(receipts)


class _PlannedLocation(Location):
    """A detached copy of a validated locator. Catalog edits require a new plan."""

    model_config = ConfigDict(frozen=True)

    @classmethod
    def pin(cls, location: Location) -> "_PlannedLocation":
        return cls.model_validate(location.model_dump(exclude_unset=True))


@dataclass(frozen=True)
class PushEntry:
    """Immutable upload route and local input path. Replan to change the target."""

    local: Path
    route: Counterpart = field(compare=False)
    relative: Path | None
    _key: tuple = field(init=False, repr=False)
    resource: str | None = None
    conversion: DocumentConversion | None = None

    def __post_init__(self) -> None:
        if self.relative is not None and (
            self.relative.is_absolute()
            or ".." in self.relative.parts
            or not self.relative.name
        ):
            raise ValueError(f"Unsafe relative upload path: {self.relative}")
        route = replace(
            self.route,
            location=_PlannedLocation.pin(self.route.location),
            address=_PlannedLocation.pin(self.location),
            boundaries=tuple(map(_PlannedLocation.pin, self.route.boundaries)),
        )
        object.__setattr__(self, "route", route)
        object.__setattr__(self, "_key", destination_key(self.location, self.relative))
        client_class_for(self.service_type)._validate_upload(
            self.location, self.relative, None if self.conversion else self.local
        )

    @property
    def location(self) -> Location:
        if self.route.address is None:
            raise ValueError("Upload requires a resolved target")
        return self.route.address

    @property
    def service_type(self) -> ServiceType:
        service = self.location.service_type
        if service is None:
            raise ValueError("Missing upload provider")
        return service

    @property
    def destination(self) -> str:
        if self.service_type is ServiceType.S3:
            return f"s3://{self.location.bucket}/{self.location.remote_path}"
        remote = self.route.location.target_path()
        if self.relative is None:
            return remote
        if self.service_type is ServiceType.GOOGLE_DRIVE:
            return f"{remote} :: {self.relative.as_posix()}"
        return f"{remote.rstrip('/')}/{quote(self.relative.as_posix(), safe='/')}"


def plan_push(
    descriptor: Path | Catalog,
    *,
    root: Path | None = None,
    selector: str | None = None,
    recursive: bool = False,
) -> tuple[PushEntry, ...]:
    """Publish path to targets, never sources; validate everything before auth.

    Pass a descriptor path or an in-memory Catalog with all links expanded.
    Paths compose through containing catalogs under root (cwd by default). Catalog targets are folders;
    children inherit them using paths relative to the declaring catalog's path,
    or root when absent. Explicit child targets replace inherited ones; {} opts
    out. A catalog with children publishes only those children. Only explicit recursive selection copies a leaf directory. Explicit resource targets are file URLs unless
    entityType is Directory/Container. Google Drive folder URLs also identify
    directory targets without an entityType hint.
    """
    root = (root or Path.cwd()).resolve()
    document = _catalog(descriptor)
    selected, rows = _scope(document, selector, recursive)
    entries: list[PushEntry] = []
    destinations: dict[tuple, PushEntry] = {}

    def add(
        local: Path, relative: Path | None, resource: str | None, route: Counterpart
    ) -> None:
        if route.location.entity_type == "Form":
            raise ValueError(
                "Use plan_forms for form targets, which cannot receive file uploads"
            )
        target = route.address
        assert target is not None
        target_path = route.location.target_path()
        if not local.is_file():
            raise ValueError(f"Upload input must be a file: {local}")
        conversion = _document_conversion(
            _document_format(local),
            _location_format(target, target_path),
            direction="push",
        )
        if relative is not None and conversion:
            relative = relative.with_suffix(
                ".docx" if conversion == "md-to-docx" else ".md"
            )
        entry = PushEntry(local, route, relative, resource, conversion)
        key = entry._key
        if key in destinations:
            prior = destinations[key]
            if (
                prior.local != local
                or prior.conversion != conversion
                or prior.location.format != target.format
            ):
                raise ValueError(f"Multiple local files target {entry.destination}")
            if prior.location.auth_profile != target.auth_profile:
                raise ValueError(
                    "Conflicting authentication profiles for one destination"
                )
            if prior.route.boundaries == entry.route.boundaries:
                return
            # Keep both until execution has verified both sets of ancestors.
        destinations[key] = entry
        entries.append(entry)

    for row in rows:
        if recursive and row is selected:
            assert row.effective_path is not None
            directory = _local_artifact_path(row.effective_path, root)
            if not directory.is_dir():
                raise ValueError(f"Upload directory missing: {directory}")
            for route in counterparts(document, row, "push").values():
                if route.owner != row.name_path:
                    raise ValueError(
                        "Recursive push requires a folder target on the selected catalog"
                    )
                for path in sorted(directory.rglob("*")):
                    local = local_path(str(path), root, reject_symlinks=True)
                    if local.is_file():
                        relative = local.relative_to(directory)
                        add(
                            local,
                            relative,
                            row.name_path,
                            replace(route, relative=relative.as_posix()),
                        )
        if not isinstance(row.model, Resource):
            continue
        for route in counterparts(document, row, "push").values():
            target = route.address
            assert target is not None
            if route.location.resource_path_template:
                raise ValueError(
                    "resourcePathTemplate is supported only on discovery sources"
                )
            assert row.effective_path is not None
            local = _local_artifact_path(row.effective_path, root)
            if not local.exists():
                raise ValueError(f"Upload input missing: {row.effective_path}")
            if (
                target.path is None
                and target.service_id
                and target.entity_type is None
                and not route.relative
            ):
                raise ValueError(
                    "A stable ID target requires entityType File or Directory"
                )
            folder = target.entity_type in {"Directory", "Container"}
            relative = (
                Path(route.relative)
                if route.relative
                else Path(local.name)
                if folder
                else None
            )
            add(local, relative, row.name_path, route)
    if not entries:
        raise ValueError(
            f"Upload needs at least one local file with targets{f' in {selector!r}' if selector else ''}"
        )
    return tuple(entries)


def _bound_target(
    file: PushEntry, client: Publisher, *, compare_aliases: bool
) -> BoundUpload:
    route, address = file.route, file.location
    exact_id = file.relative is None and address.service_id
    if (
        route.boundaries
        or route.relative
        or (compare_aliases and not exact_id)
        or (
            file.relative is None
            and file.service_type is ServiceType.GOOGLE_DRIVE
            and not exact_id
        )
    ):
        return client._bind_upload(address, file.relative, route.boundaries)
    return BoundUpload(address, file.relative)


def _push_conversion(file: PushEntry, client: BaseClient) -> DocumentConversion | None:
    if file.conversion:
        return file.conversion
    target_format = _location_format(file.location, file.route.location.target_path())
    source_format = _document_format(file.local)
    if (
        target_format is None
        and source_format is not None
        and file.service_type is ServiceType.GOOGLE_DRIVE
        and file.relative is None
    ):
        # Exact Drive URLs carry stable IDs, not names. Resolve the existing
        # target's metadata without changing the ID or treating /view as a name.
        target = client.get_item(file.location)
        target_format = _document_format(target.name)
    return _document_conversion(source_format, target_format, direction="push")


def push(
    files: tuple[PushEntry, ...],
    *,
    profile: str | None = None,
    run_dir: Path | None = None,
    get_client: ClientResolver | None = None,
) -> tuple[PushReceipt, ...]:
    """Publish a plan using location profiles ahead of the run's default.

    Pass get_client from managed_clients to reuse already validated identities.
    Borrowed clients remain owned by that context. All selected profiles are checked before uploading any bytes. Unnamed
    locations/runs retain legacy credentials. Files outside the plan are never
    deleted, and planning never loads authentication configuration.
    Each upload reads a private, prepared payload. Receipt hashes identify those
    bytes even if an authored input changes during publication. Output paths
    are temporary unless ``run_dir`` retains a copy. A lost upload response
    leaves the outcome unknown.
    """
    if not files:
        return ()
    execution = _run_directory(run_dir, "push")
    with (
        managed_clients() if get_client is None else nullcontext(get_client) as acquire,
        TemporaryDirectory(prefix="fileroute-push-") as temporary,
    ):
        targets = []
        for file in files:
            selected = file.location.auth_profile or profile
            client = acquire(client_class_for(file.service_type), selected)
            targets.append((file, client, selected))
        prepared: list[tuple[Callable[[], ServiceItem], PushReceipt]] = []
        destinations: dict[tuple, tuple[str, str | None]] = {}
        providers = Counter(entry.service_type for entry in files)
        for index, (file, client, selected) in enumerate(targets):
            directory = execution / f"{index:04d}" if execution else None
            receipt = PushReceipt(
                resource=file.resource,
                outcome="failed",
                stage="prepare",
                input=file.local,
                input_sha256=None,
                output=file.local,
                output_sha256=None,
                destination=file.destination,
                report=directory / "receipt.json" if directory else None,
            )
            try:
                conversion = _push_conversion(file, client)
                work = Path(temporary) / f"{index:04d}"
                work.mkdir()
                if conversion:
                    receipt = replace(receipt, stage="convert", conversion=conversion)
                    output = work / (
                        "output.docx" if conversion == "md-to-docx" else "output.md"
                    )
                    converted = _convert(file.local, output, conversion)
                    input_hash = converted.source_sha256
                    output_hash = converted.output_sha256
                else:
                    output = work / file.local.name
                    shutil.copyfile(file.local, output)
                    input_hash = output_hash = _file_sha256(output)
                client_class_for(file.service_type)._validate_payload(output)
                bound = _bound_target(
                    file, client, compare_aliases=providers[file.service_type] > 1
                )
                key = bound.key
                if key in destinations:
                    if destinations[key] == (output_hash, selected):
                        continue
                    raise ValueError(f"Multiple publications target {file.destination}")
                destinations[key] = (output_hash, selected)
                retained = output
                if directory:
                    retained = directory / "payload" / output.name
                    retained.parent.mkdir(parents=True)
                    shutil.copyfile(output, retained)
                receipt = replace(
                    receipt,
                    outcome="prepared",
                    stage="prepared",
                    input_sha256=input_hash,
                    output=retained,
                    output_sha256=output_hash,
                )
            except Exception as exc:
                _report(replace(receipt, error=str(exc)))
                raise
            _report(receipt)
            prepared.append((partial(client._upload, bound, output), receipt))
        results = []
        for publish, receipt in prepared:
            receipt = replace(receipt, outcome="unknown", stage="upload")
            _report(receipt)
            try:
                publish()
            except Exception as exc:
                _report(replace(receipt, error=str(exc)))
                raise
            receipt = replace(receipt, outcome="complete", stage="complete")
            _report(receipt)
            results.append(receipt)
    return tuple(results)


__all__ = [
    "DocumentConversion",
    "PullEntry",
    "PullReceipt",
    "PushEntry",
    "PushReceipt",
    "plan_pull",
    "plan_push",
    "pull",
    "push",
]
