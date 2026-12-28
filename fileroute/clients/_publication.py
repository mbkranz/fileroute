"""Internal publishing contract. Only hierarchical providers share traversal."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from fileroute.item import ServiceItem
from fileroute.models import Location
from fileroute.resolution import destination_key, target_address


@dataclass(frozen=True)
class BoundUpload:
    """The resolved file, or the closest parent and remaining child path."""

    address: Location
    remaining: Path | None

    @property
    def key(self) -> tuple:
        return destination_key(self.address, self.remaining)


class Publisher(Protocol):
    def _bind_upload(
        self, address: Location, relative: Path | None, boundaries: tuple[Location, ...]
    ) -> BoundUpload: ...
    def _upload(self, target: BoundUpload, payload: Path) -> ServiceItem: ...


def bind_tree(
    lookup: Callable[[Location], ServiceItem],
    address: Location,
    relative: Path | None,
    boundaries: tuple[Location, ...],
) -> BoundUpload:
    """Resolve each scope and bind to the nearest existing item before any write."""

    direct = relative is None
    try:
        item = lookup(address)
    except FileNotFoundError:
        if not direct or address.service_id or not address.remote_path:
            raise
        parent, _, name = address.remote_path.rpartition("/")
        relative = Path(name)
        parent_address = address.model_copy(
            update={"remote_path": parent, "entity_type": "Directory"}
        )
        item = lookup(parent_address)
        if not item.is_directory:
            raise ValueError("Upload parent must be a directory")
    else:
        if direct and item.is_directory or not direct and not item.is_directory:
            raise ValueError("Target kind differs from the planned destination")
    if address.service_id and item.id != address.service_id:
        raise ValueError("Target item differs from the authored ID")
    if item.service_type != address.service_type:
        raise ValueError("Target provider differs from the authored location")
    previous = None
    for boundary in boundaries:
        boundary_address = target_address(boundary)
        root = lookup(boundary_address)
        if not root.is_directory or (
            boundary_address.service_id and root.id != boundary_address.service_id
        ):
            raise ValueError("Target collection identity or type differs")
        if previous is not None:
            root.require_descendant_of(previous)
        previous = root
    if previous is not None:
        item.require_descendant_of(previous)
    if item.is_directory:
        assert relative is not None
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
        serviceId=item.id,
        serviceType=address.service_type,
        entityType="Directory" if item.is_directory else "File",
        driveId=item.drive_id,
        authProfile=address.auth_profile,
    )
    return BoundUpload(binding, relative if item.is_directory else None)
