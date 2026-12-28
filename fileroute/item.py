from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Iterator

from fileroute.exceptions import AmbiguousPathError
from fileroute.models import Catalog, CatalogLink, Location, Resource, ServiceType

if TYPE_CHECKING:
    from fileroute.resolution import ResolvedLocation


def _index_path(path: str | Path) -> str:
    return str(path).replace("\\", "/").strip("/")


def _registered_name(name: str) -> str:
    key = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "item"
    return key if re.match(r"[A-Za-z_]", key) else "item-" + key


@dataclass(frozen=True)
class FileMatch:
    """A file, its POSIX path below the searched root, and named captures."""

    item: ServiceItem
    relative_path: str
    path_properties: dict[str, Any]


@dataclass
class _TraversalIndex:
    """In-memory hierarchy snapshot shared by related runtime items."""

    items_by_id: dict[str, "ServiceItem"] = field(default_factory=dict)
    children_by_id: dict[str, list["ServiceItem"]] = field(default_factory=dict)
    scanned_roots: set[str] = field(default_factory=set)

    def add(self, item: "ServiceItem") -> None:
        item_id = str(item.id)
        self.items_by_id[item_id] = item
        item._traversal_index = self

    def add_children(
        self, parent: "ServiceItem", children: Iterable[ServiceItem]
    ) -> list["ServiceItem"]:
        ordered = sorted(
            children, key=lambda item: (item.path, item.name, str(item.id))
        )
        self.add(parent)
        parent_id = str(parent.id)
        for child in ordered:
            if getattr(child, "_parent_id", None) is None:
                child._traversal_parent_id = parent_id
            self.add(child)
        self.children_by_id[parent_id] = ordered
        return ordered

    def children(self, item: "ServiceItem") -> list["ServiceItem"] | None:
        return self.children_by_id.get(str(item.id))


class ServiceItem(ABC):
    """Base interface for files and directories in a remote service."""

    _traversal_index: _TraversalIndex | None = None
    _traversal_parent_id: str | None = None

    def __repr__(self) -> str:

        path = getattr(self, "path", None)
        if path is not None:
            name = getattr(self, "name", None)
            source_url = getattr(self, "source_url", None)
            return (
                f"{type(self).__name__}("
                f"service_type={getattr(self, 'service_type', None)!r}, "
                f"path={path!r}, "
                f"name={name!r}, "
                f"source_url={source_url!r}, "
                f"id={getattr(self, 'id', None)!r})"
            )
        return f"{type(self).__name__}()"

    @property
    @abstractmethod
    def id(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def path(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def service_type(self) -> ServiceType:
        raise NotImplementedError

    @property
    @abstractmethod
    def source_url(self) -> str:
        raise NotImplementedError

    @property
    @abstractmethod
    def is_directory(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def refresh(self, *, include_children: bool = True) -> "ServiceItem":
        """Refresh this runtime item from its backing service."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Concrete shared behaviour
    # ------------------------------------------------------------------

    @property
    @abstractmethod
    def children(self) -> list["ServiceItem"]:
        """Direct child items for directories; always empty for files."""
        raise NotImplementedError

    @property
    def parent_id(self) -> str | None:
        """Best-known parent identifier for this item, when available.

        ``_parent_id`` is provider metadata from remote APIs. When unavailable,
        ``_traversal_parent_id`` is a runtime fallback inferred when caching
        direct children or scanning descendants.
        """
        return getattr(self, "_parent_id", None) or getattr(
            self, "_traversal_parent_id", None
        )

    @property
    def parent(self) -> ServiceItem | None:
        """Best-known parent item from the active traversal snapshot."""
        parent_id = self.parent_id
        if parent_id is None:
            return None
        index = self._traversal_index
        if index is None:
            return None
        return index.items_by_id.get(str(parent_id))

    def _indexed_children(self) -> list["ServiceItem"] | None:
        index = self._traversal_index
        return index.children(self) if index is not None else None

    def _cache_children(self, children: Iterable[ServiceItem]) -> list["ServiceItem"]:
        index = self._traversal_index or _TraversalIndex()
        return index.add_children(self, children)

    def _resolve_children(self, name: str) -> list["ServiceItem"]:
        return [child for child in self.children if child.name == name]

    def _scan_descendants(self) -> list["ServiceItem"]:
        """Return all descendants, using direct children as the fallback."""
        descendants: list[ServiceItem] = []
        for child in self.children:
            child._traversal_parent_id = str(self.id)
            descendants.append(child)
            if child.is_directory:
                descendants.extend(child._scan_descendants())
        return descendants

    def _cache_descendants(self, descendants: list["ServiceItem"]) -> _TraversalIndex:
        index = self._traversal_index or _TraversalIndex()
        index.add(self)
        by_parent_id: dict[str, list[ServiceItem]] = {}

        for item in descendants:
            index.add(item)
            parent_id = getattr(item, "_parent_id", None) or getattr(
                item, "_traversal_parent_id", None
            )
            if parent_id is not None:
                by_parent_id.setdefault(str(parent_id), []).append(item)

        for parent_id, children in by_parent_id.items():
            index.children_by_id[parent_id] = sorted(
                children, key=lambda item: (item.path, item.name, str(item.id))
            )
        for item in descendants:
            if item.is_directory:
                index.children_by_id.setdefault(str(item.id), [])
        index.children_by_id.setdefault(str(self.id), [])
        index.scanned_roots.add(str(self.id))
        return index

    def _invalidate_traversal(self) -> None:
        index = self._traversal_index
        if index is None:
            return
        for item in index.items_by_id.values():
            item._traversal_index = None
        self._traversal_index = None

    @property
    def drive_id(self) -> str | None:
        """Provider namespace, when present."""
        return None

    @property
    def version(self) -> str | None:
        """Observed change token. Historical version IDs are provider-specific."""
        return None

    def _ancestor(self, parent_id: str) -> ServiceItem:
        raise NotImplementedError("Provider must resolve the parent by ID")

    def require_descendant_of(self, root: ServiceItem) -> None:
        """Prove the live parent chain including the collection itself."""
        if not root.is_directory or self.service_type != root.service_type:
            raise ValueError("Collection root type or provider differs")
        current = self
        seen = set()
        while (
            current.id and current.id not in seen and current.drive_id == root.drive_id
        ):
            if current.id == root.id:
                return
            seen.add(current.id)
            parent = current.parent_id
            if not parent:
                break
            current = self._ancestor(parent)
            if current.id != parent or not current.is_directory:
                break
        raise ValueError("Could not verify item within its named collection")

    def check_discovery_root(self) -> None:
        """Enforce native restrictions before listing a collection."""

    def include_child(self, child: ServiceItem) -> bool:
        """Exclude provider aliases and reject invalid hierarchy edges."""
        return True

    def get_path(self, relative_path: str | Path) -> "ServiceItem":
        """Resolve a descendant item by traversing child names in *relative_path*.

        The input path is normalized to POSIX-style segments (``\\`` → ``/``) and
        ignores empty segments and ``.`` markers. Providers use their native
        path or exact-child lookup where available.

        """
        raw_path = str(relative_path).replace("\\", "/")
        requires_directory = raw_path.endswith("/") and raw_path.strip("/") not in {
            "",
            ".",
        }
        parts = [part for part in raw_path.split("/") if part and part != "."]
        if ".." in parts:
            raise ValueError("Remote relative paths cannot contain '..'")
        if not parts:
            if requires_directory and not self.is_directory:
                raise NotADirectoryError(f"{self.path!r} is not a directory")
            return self

        current: ServiceItem = self
        for index, part in enumerate(parts):
            if not current.is_directory:
                raise NotADirectoryError(
                    f"Cannot resolve {part!r} below file {current.path!r}"
                )
            matches = current._resolve_children(part)
            if not matches:
                raise FileNotFoundError(
                    f"Path segment {part!r} was not found below {current.path!r}"
                )
            if len(matches) > 1:
                raise AmbiguousPathError(
                    f"Path segment {part!r} is ambiguous below {current.path!r}"
                )
            current = matches[0]
            if index < len(parts) - 1 and not current.is_directory:
                raise NotADirectoryError(
                    f"Cannot resolve descendants below file {current.path!r}"
                )

        if requires_directory and not current.is_directory:
            raise NotADirectoryError(f"{current.path!r} is not a directory")
        return current

    def iter_items(self, *, recursive: bool = True) -> Iterator["ServiceItem"]:
        """Yield child files and directories in deterministic path order."""
        if not self.is_directory:
            raise NotADirectoryError(
                f"{self.path!r} is not a directory, cannot iterate descendants"
            )
        if not recursive:
            yield from self.children
            return

        index = self._traversal_index
        if index is None or str(self.id) not in index.scanned_roots:
            index = self._cache_descendants(self._scan_descendants())

        descendants: list[ServiceItem] = []
        pending = list(index.children_by_id.get(str(self.id), []))
        while pending:
            item = pending.pop(0)
            descendants.append(item)
            if item.is_directory:
                pending.extend(index.children_by_id.get(str(item.id), []))
        yield from sorted(
            descendants, key=lambda item: (item.path, item.name, str(item.id))
        )

    def iter_files(self, *, recursive: bool = True) -> Iterator["ServiceItem"]:
        """Yield file descendants, excluding directories and the starting item."""
        yield from (
            item
            for item in self.iter_items(recursive=recursive)
            if not item.is_directory
        )

    def iter_file_matches(self, resource_path_template: str) -> Iterator[FileMatch]:
        """Match files below this folder or prefix using a source-relative template.

        The caller owns the client. Exhaust the iterator to verify that every
        folder listing succeeded. An empty iterator is a valid result.
        """
        from fileroute.discovery import _compile_source_template, _iter_file_matches

        return _iter_file_matches(
            self, _compile_source_template(resource_path_template)
        )

    def download(self, target: Path | str) -> None:
        """Download this item to *target*.

        For directories, walks all leaf files via :meth:`iter_files` and
        writes each one relative to *target*.  For files, concrete
        subclasses must override this method; the default raises
        :exc:`NotImplementedError`.
        """
        if self.is_directory:
            target_root = Path(target)
            target_root.mkdir(parents=True, exist_ok=True)
            root_path = Path(_index_path(self.path))
            for child in self.iter_files():
                child_path = Path(_index_path(child.path))
                try:
                    relative_path = child_path.relative_to(root_path)
                except ValueError:
                    relative_path = child_path
                child.download(target_root / relative_path)
            return
        raise NotImplementedError(
            f"File download is not implemented for {type(self).__name__}. "
            "Concrete subclasses must override download()."
        )

    def source_metadata(self, source: Location | None = None) -> ResolvedLocation:
        """Report known provider facts; a runtime display path is not evidence."""
        from fileroute.resolution import ResolvedLocation

        return ResolvedLocation(
            self.service_type,
            service_id=self.id,
            entity_type="Directory" if self.is_directory else "File",
            uri=self.source_url or None,
        )

    def _catalog_source(
        self,
        *,
        auth_profile: str | None = None,
        root: ServiceItem | None = None,
        relative_path: str | None = None,
    ) -> Location:
        from fileroute.resolution import _observed_source_path, source_address

        observed = self.source_metadata()
        context = dict(observed.context)
        path = observed.remote_path
        if root is not None and relative_path is not None:
            if self.service_type == ServiceType.GOOGLE_DRIVE:
                context["root_id"] = root.id
                path = relative_path
            elif self.service_type == ServiceType.SHAREPOINT and path is None:
                root_path = root.source_metadata().remote_path
                if root_path is not None:
                    path = f"{root_path}/{relative_path}"
        data = {
            key: value
            for key, value in {
                **context,
                "path": _observed_source_path(path),
                "uri": observed.uri,
                "service_id": observed.service_id,
                "service_type": observed.service_type,
                "entity_type": observed.entity_type,
                "auth_profile": auth_profile,
            }.items()
            if value is not None
        }
        locator = "serviceId"
        if not observed.service_id or (
            self.service_type == ServiceType.SHAREPOINT and not context.get("drive_id")
        ):
            locator = "uri"
            data.pop("service_id", None)
            if not observed.uri:
                raise ValueError(
                    f"No scoped ID or URI for {self.service_type} item {self.id!r}"
                )
        if sum(field in data for field in ("path", "uri", "service_id")) > 1:
            data["locate_by"] = locator
        location = Location.model_validate(data)
        source_address(location)
        return location

    def to_catalog(self) -> Catalog | Resource:
        """Export local artifact paths and canonical remote sources."""
        source = self._catalog_source()
        if not self.is_directory:
            format_str = None
            if "." in self.name:
                format_str = self.name.rsplit(".", 1)[-1].lower()
            return Resource(
                title=self.name,
                path=self.path,
                sources={"source": source},
                entityType="File",
                format=format_str,
            )
        resources: dict[str, Resource] = {}
        catalogs: dict[str, Catalog | CatalogLink] = {}
        for child in self.children:
            key = _registered_name(child.name)
            if key.casefold() in {name.casefold() for name in [*catalogs, *resources]}:
                raise ValueError(
                    f"Generated registered name collision: {key}; author a descriptor explicitly"
                )
            entry = child.to_catalog()
            entry.path = (
                Path(_index_path(child.path))
                .relative_to(_index_path(self.path))
                .as_posix()
            )
            if isinstance(entry, Catalog):
                catalogs[key] = entry
            elif isinstance(entry, Resource):
                resources[key] = entry
        return Catalog(
            title=self.name,
            path=self.path,
            sources={"source": source},
            entityType="Directory",
            resources=resources,
            catalogs=catalogs,
        )


__all__ = ["FileMatch", "ServiceItem"]
