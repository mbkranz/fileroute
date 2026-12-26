"""Plan resolved metadata offline, then execute through provider clients.

Plans are concrete in-memory transfer entries. They are not persisted lockfiles:
remote permissions and directory contents are checked during execution.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from hashlib import file_digest
import json
import mimetypes
import os
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Iterator, Literal
from pathlib import Path, PureWindowsPath
from urllib.parse import quote, unquote, urlparse
from uuid import uuid4

from fileroute.models import Catalog, CatalogLink, Resource, Location, ServiceType
from fileroute.clients import get_provider
from fileroute.clients.base import BaseClient
from fileroute.clients.googledrive import DEFAULT_EXPORTS
from fileroute.descriptor import (
    find,
    load,
    walk,
    Counterpart,
    EntityPath,
    counterparts,
    save,
    local_path,
    _local_artifact_path,
    _match,
)
from fileroute.item import ServiceItem
from fileroute.resolution import (
    ResolvedLocation,
    lookup_item,
    target_address,
    refresh_source,
    source_address,
)
from fileroute.conversion import (
    ConversionResult,
    DocxToMarkdownRequest,
    MarkdownToDocxRequest,
    docx_to_markdown,
    markdown_to_docx,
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


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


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
        row.origin_descriptor for row in walk(document, include_self=True)
    } - {None}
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
            not entity.sources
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
        provider = get_provider(service)
        if not provider.capabilities.supports_download:
            raise ValueError(f"Pull is not implemented for {service}")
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


@contextmanager
def _transfer_clients(
    entries: tuple[PullEntry, ...] | tuple[PushEntry, ...], *, profile: str | None
) -> Iterator[dict[tuple[ServiceType, str | None], BaseClient]]:
    """Prepare each selected client before transfers and close it on scope exit."""
    keys = (
        (
            entry.service_type,
            (entry.location.auth_profile if entry.location is not None else None)
            or profile,
        )
        for entry in entries
    )
    with _location_clients(keys) as clients:
        yield clients


@contextmanager
def _location_clients(
    keys: Iterator[tuple[ServiceType, str | None]],
) -> Iterator[dict[tuple[ServiceType, str | None], BaseClient]]:
    """Open each distinct provider/profile pair and close it on scope exit."""
    with ExitStack() as stack:
        clients: dict[tuple[ServiceType, str | None], BaseClient] = {}
        for key in keys:
            service_type, selected = key
            if key not in clients:
                if selected is None:
                    clients[key] = get_provider(service_type).build_default()
                else:
                    from fileroute.auth.profiles import build_profile_client

                    clients[key] = build_profile_client(selected, service_type)
                stack.callback(clients[key].close)
        yield clients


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
    exported_mime = DEFAULT_EXPORTS.get(mime)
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
    exported = DEFAULT_EXPORTS.get(mime, mime)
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


def _check_source_boundaries(
    client: BaseClient, item: ServiceItem, boundaries: tuple[Location, ...]
) -> None:
    for loc in reversed(boundaries):
        boundary = lookup_item(client, loc)
        _require_descendant(client, item, boundary)
        item = boundary


def _pull_item(client: BaseClient, entry: PullEntry) -> ServiceItem:
    if entry.location is None:
        return client.get_from_weburl(entry.remote)
    item = lookup_item(client, entry.location)
    if entry.route:
        _check_source_boundaries(client, item, entry.route.boundaries)
        if entry.route.relative:
            root = item
            item = root.get_path(entry.route.relative)
            _require_descendant(client, item, root)
    return item


def _source_version(item: Any) -> str | None:
    version = getattr(item, "version", None) or getattr(item, "_version", None)
    if version is None:
        payload = getattr(item, "_api_payload", {})
        if isinstance(payload, dict):
            version = payload.get("version") or payload.get("eTag")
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
    if not isinstance(parent, (Catalog, Resource)) or name not in parent.sources:
        raise ValueError(f"Pulled source no longer exists: {entry.source_pointer}")
    source = parent.sources[name]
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
    parent.sources[name] = updated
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
    with _transfer_clients(entries, profile=profile) as clients, ExitStack() as staging:
        files = []
        observations: dict[PullEntry, ResolvedLocation | None] = {}
        destinations = set()
        for entry in entries:
            selected = (
                entry.location.auth_profile if entry.location is not None else None
            ) or profile
            client = clients[(entry.service_type, selected)]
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
                    files.append((child, target, entry, None))
                if len(files) == start:
                    files.append((item, entry.local, entry, None))
            else:
                files.append((
                    item,
                    local_path(
                        str(entry.local), entry.local.parent, reject_symlinks=True
                    ),
                    entry,
                    _pull_conversion(item, entry.local, entry),
                ))
        for item, target, entry, conversion in files:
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
        for _, target, _, conversion in files:
            if conversion == "docx-to-md":
                bundle = target.parent / f"{target.stem}.assets"
                if any(
                    path == bundle or path.is_relative_to(bundle)
                    for path in destinations
                ):
                    raise ValueError(
                        f"Pull destination overlaps retained review assets: {bundle}"
                    )
        remaining = Counter(entry for _, _, entry, _ in files)
        receipt_indices: dict[PullEntry, list[int]] = {}
        for index, (item, target, entry, conversion) in enumerate(files):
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
                        profile_key = (
                            entry.location.auth_profile if entry.location else None
                        ) or profile
                        reader = clients[(entry.service_type, profile_key)]
                        if entry.directory:
                            fresh = reader.get_from_weburl(item.source_url)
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


@dataclass(frozen=True)
class PushEntry:
    local: Path
    remote: str
    relative: Path
    service_type: ServiceType
    direct_file: bool = False
    location: Location | None = field(default=None, compare=False, repr=False)
    root: Path | None = None
    resource: str | None = None
    conversion: DocumentConversion | None = None

    route: Counterpart | None = field(default=None, compare=False, repr=False)

    @property
    def destination(self) -> str:
        if self.service_type is ServiceType.S3 and self.location is not None:
            return f"s3://{self.location.bucket}/{self.location.remote_path}"
        if self.service_type is ServiceType.GOOGLE_DRIVE and not self.direct_file:
            # A Drive folder URL is an ID, not a hierarchical URL prefix.
            return f"{self.remote} :: {self.relative.as_posix()}"
        return (
            self.remote
            if self.direct_file
            else f"{self.remote.rstrip('/')}/{quote(self.relative.as_posix(), safe='/')}"
        )


def _destination_key(entry: PushEntry) -> str:
    """Remote identities stay independent of authentication and processing state."""
    loc = entry.location
    if loc and loc.service_id and entry.service_type != ServiceType.S3:
        return repr((
            entry.service_type,
            loc.drive_id,
            loc.service_id,
            None if entry.direct_file else entry.relative.as_posix(),
        ))
    if (
        loc
        and loc.remote_path
        and loc.path
        and "://" not in loc.path
        and entry.service_type != ServiceType.S3
    ):
        return repr((
            entry.service_type,
            loc.site_id or loc.site,
            loc.drive_id or loc.drive,
            loc.root_id,
            loc.remote_path,
            None if entry.direct_file else entry.relative.as_posix(),
        ))
    return (
        unquote(entry.destination).casefold()
        if entry.service_type is ServiceType.SHAREPOINT
        else entry.destination
    )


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
    destinations: dict[str, PushEntry] = {}

    def add(
        local: Path, relative: Path | None, resource: str | None, route: Counterpart
    ) -> None:
        if route.location.entity_type == "Form":
            raise ValueError(
                "Use plan_forms for form targets, which cannot receive file uploads"
            )
        target = route.address
        assert target is not None
        service = target.service_type
        provider = get_provider(service)
        if not provider.capabilities.supports_upload:
            raise ValueError(f"Upload is not implemented for {service}")
        target_path = route.location.target_path()
        url = urlparse(target_path)
        if (url.query or url.fragment) and not (
            service is ServiceType.GOOGLE_DRIVE and provider.recognizes_url(target_path)
        ):
            raise ValueError(
                "Upload needs a direct folder/file URL without a query or fragment"
            )
        if (
            "your-tenant" in target_path.casefold()
            or "your-site" in target_path.casefold()
        ):
            raise ValueError(
                "Replace the SharePoint placeholder target before uploading"
            )
        if not local.is_file():
            raise ValueError(f"Upload input must be a file: {local}")
        conversion = _document_conversion(
            _document_format(local),
            _location_format(target, target_path),
            direction="push",
        )
        if (
            service is ServiceType.SHAREPOINT
            and conversion is None
            and local.stat().st_size > 250_000_000
        ):
            raise ValueError(
                f"File exceeds Microsoft Graph's 250 MB PUT limit: {local}"
            )
        if (
            service is ServiceType.GOOGLE_DRIVE
            and target.entity_type == "File"
            and "/folders/" in url.path
        ):
            raise ValueError(
                f"Google Drive folder URL cannot be a file target: {target.path}"
            )
        direct = relative is None
        if service is ServiceType.S3:
            if not direct:
                raise ValueError("S3 push requires explicit file targets")
            from fileroute.clients.s3 import S3Client

            _, object_key = S3Client._target_bucket_key(target, exact_file=True)
            relative = Path(object_key.rsplit("/", 1)[-1])
        if direct:
            if service is ServiceType.GOOGLE_DRIVE:
                if not target.service_id and target.entity_type != "File":
                    raise ValueError(
                        f"Google Drive file target {target.path!r} needs an ID; "
                        "use a file URL or a folder target to create a file"
                    )
                # File URLs end in /view or /edit, neither is a filename.
                relative = Path(local.name)
            elif relative is None:
                name = unquote(url.path.rsplit("/", 1)[-1])
                if not name or name in {".", ".."} or "/" in name or "\\" in name:
                    raise ValueError(f"Invalid remote file path: {target.path}")
                relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Unsafe relative upload path: {relative}")
        if not direct and conversion:
            relative = relative.with_suffix(
                ".docx" if conversion == "md-to-docx" else ".md"
            )
        entry = PushEntry(
            local,
            target_path,
            relative,
            service,
            direct,
            target,
            root,
            resource,
            conversion=conversion,
            route=route,
        )
        # Decoding catches authored aliases for the same remote file.
        key = _destination_key(entry)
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
            if prior.route.boundaries == route.boundaries:
                return
            # Keep both until execution has verified both sets of ancestors.
        destinations[key] = entry
        entries.append(entry)

    for row in rows:
        if recursive and row is selected:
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
            folder = (
                target.entity_type in {"Directory", "Container"}
                or target.service_type is ServiceType.GOOGLE_DRIVE
                and "/folders/" in (target.path or "")
            )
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


def _require_descendant(
    client: BaseClient, item: ServiceItem, root: ServiceItem
) -> None:
    if not root.is_directory or item.service_type != root.service_type:
        raise ValueError("Collection root type or provider differs")
    if root.service_type == ServiceType.S3:
        if item.bucket == root.bucket and item.key.startswith(
            root.key.rstrip("/") + "/" if root.key else ""
        ):
            return
    else:
        seen = set()
        current = item
        while current.id and current.id not in seen:
            if (
                root.service_type == ServiceType.SHAREPOINT
                and current._drive_id != root._drive_id
            ):
                break
            if current.id == root.id:
                return
            seen.add(current.id)
            parent = current.parent_id
            if not parent:
                break
            if root.service_type == ServiceType.SHAREPOINT:
                current = client.get_from_id(parent, drive_id=root._drive_id)
            else:
                current = client.get_from_id(parent)
            if current.id != parent or not current.is_directory:
                break
    raise ValueError("Could not verify item within its named collection")


def _bound_target(
    file: PushEntry, client: BaseClient, *, compare_aliases: bool = False
) -> tuple[PushEntry, str]:
    """Validate each scoped destination without creating folders or uploading bytes."""
    route = file.route
    if (
        not route
        or not (
            route.relative
            or route.boundaries
            or (compare_aliases and not (file.direct_file and file.location.service_id))
            or (
                file.direct_file
                and file.service_type == ServiceType.GOOGLE_DRIVE
                and not file.location.service_id
            )
        )
        or file.service_type == ServiceType.S3
    ):
        return file, _destination_key(file)
    from fileroute.exceptions import GraphApiDriveError

    address = file.location
    assert address is not None
    relative = file.relative
    try:
        item = client.get_from_location(address)
    except (FileNotFoundError, GraphApiDriveError) as exc:
        if isinstance(exc, GraphApiDriveError) and exc.status_code != 404:
            raise
        if not file.direct_file or address.service_id or not address.remote_path:
            raise
        parent, _, name = address.remote_path.rpartition("/")
        relative = Path(name)
        parent_address = address.model_copy(
            update={"remote_path": parent, "entity_type": "Directory"}
        )
        item = client.get_from_location(parent_address)
    else:
        if (
            file.direct_file
            and item.is_directory
            or not file.direct_file
            and not item.is_directory
        ):
            raise ValueError("Target kind differs from the planned destination")
    if address.service_id and item.id != address.service_id:
        raise ValueError("Target item differs from the authored ID")
    if item.service_type != file.service_type:
        raise ValueError("Target provider differs from the authored location")
    previous = None
    for boundary in route.boundaries:
        boundary_address = target_address(boundary)
        root = client.get_from_location(boundary_address)
        if not root.is_directory or (
            boundary_address.service_id and root.id != boundary_address.service_id
        ):
            raise ValueError("Target collection identity or type differs")
        if previous is not None:
            _require_descendant(client, root, previous)
        previous = root
    if previous is not None:
        _require_descendant(client, item, previous)
    if item.is_directory:
        for i, part in enumerate(relative.parts):
            try:
                child = item.get_path(part)
            except FileNotFoundError:
                relative = Path(*relative.parts[i:])
                break
            if child.parent_id != item.id:
                raise ValueError("Provider child is outside its expected parent")
            if child.is_directory != (i + 1 < len(relative.parts)):
                raise ValueError(
                    "Destination path is occupied by a different item type"
                )
            item = child
    if not item.id:
        raise ValueError("Cannot bind publication to an unidentified item")
    binding = Location(
        service_id=item.id,
        service_type=file.service_type,
        entity_type="Directory" if item.is_directory else "File",
        drive_id=getattr(item, "_drive_id", None),
        auth_profile=address.auth_profile,
    )
    bound = replace(
        file, location=binding, relative=relative, direct_file=not item.is_directory
    )
    return bound, _destination_key(bound)


def _push_conversion(file: PushEntry, client: BaseClient) -> DocumentConversion | None:
    if file.conversion:
        return file.conversion
    target_format = _location_format(file.location, file.remote)
    source_format = _document_format(file.local)
    if (
        target_format is None
        and source_format is not None
        and file.service_type is ServiceType.GOOGLE_DRIVE
        and file.direct_file
        and file.location is not None
    ):
        # Exact Drive URLs carry stable IDs, not names. Resolve the existing
        # target's metadata without changing the ID or treating /view as a name.
        target = client.get_from_location(file.location)
        target_format = _document_format(target.name)
    return _document_conversion(source_format, target_format, direction="push")


def push(
    files: tuple[PushEntry, ...],
    *,
    profile: str | None = None,
    run_dir: Path | None = None,
) -> tuple[PushReceipt, ...]:
    """Publish a plan using location profiles ahead of the run's default.

    All selected profiles are checked before uploading any bytes. Unnamed
    locations/runs retain legacy credentials. Files outside the plan are never
    deleted, and planning never loads authentication configuration.
    Each upload reads a private, prepared payload. Receipt hashes identify those
    bytes even if an authored input changes during publication. Output paths
    are temporary unless ``run_dir`` retains a copy. A lost upload response
    leaves the outcome unknown.
    """
    if not files:
        return ()
    if any(
        "your-tenant" in file.remote.casefold() or "your-site" in file.remote.casefold()
        for file in files
    ):
        raise ValueError("Replace the SharePoint placeholder target before uploading")
    execution = _run_directory(run_dir, "push")
    with (
        _transfer_clients(files, profile=profile) as clients,
        TemporaryDirectory(prefix="fileroute-push-") as temporary,
    ):
        prepared: list[tuple[PushEntry, PushReceipt]] = []
        destinations: dict[str, tuple[str, str | None]] = {}
        providers = [entry.service_type for entry in files]
        for index, file in enumerate(files):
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
                if (
                    file.service_type in {ServiceType.GOOGLE_DRIVE, ServiceType.S3}
                    and file.direct_file
                    and file.location is None
                ):
                    raise ValueError("Exact file upload requires a resolved target")
                selected = (
                    file.location.auth_profile if file.location is not None else None
                ) or profile
                conversion = _push_conversion(
                    file, clients[(file.service_type, selected)]
                )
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
                effective = replace(file, local=output, conversion=conversion)
                if (
                    effective.service_type is ServiceType.SHAREPOINT
                    and output.stat().st_size > 250_000_000
                ):
                    raise ValueError(
                        f"File exceeds Microsoft Graph's 250 MB PUT limit: {output}"
                    )
                effective, key = _bound_target(
                    effective,
                    clients[(file.service_type, selected)],
                    compare_aliases=providers.count(file.service_type) > 1,
                )
                if key in destinations:
                    if destinations[key] == (output_hash, selected):
                        continue
                    raise ValueError(
                        f"Multiple publications target {effective.destination}"
                    )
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
            prepared.append((effective, receipt))
        results = []
        for file, receipt in prepared:
            selected = (
                file.location.auth_profile if file.location is not None else None
            ) or profile
            client = clients[(file.service_type, selected)]
            receipt = replace(receipt, outcome="unknown", stage="upload")
            _report(receipt)
            try:
                if file.direct_file and (
                    file.service_type in {ServiceType.GOOGLE_DRIVE, ServiceType.S3}
                    or file.location
                    and file.location.service_id
                ):
                    assert (
                        file.location is not None
                    )  # Checked during batch preparation.
                    client.upload_to_file(file.location, file.local)
                else:
                    folder = (
                        file.remote.rsplit("/", 1)[0]
                        if file.direct_file
                        else file.remote
                    )
                    if file.location is not None and hasattr(
                        client, "upload_to_location"
                    ):
                        location = file.location.model_copy(deep=True)
                        if file.direct_file:
                            location.path = folder
                            location.service_id = (
                                None  # Exact file ID is not a folder ID.
                            )
                            if location.remote_path is not None:
                                location.remote_path = location.remote_path.rpartition(
                                    "/"
                                )[0]
                        client.upload_to_location(location, file.relative, file.local)
                    else:
                        client.upload_to_folder(folder, file.relative, file.local)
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
