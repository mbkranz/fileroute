"""Built-in clients selected by the descriptor's ServiceType enum."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, TypeVar, cast
from contextlib import ExitStack, contextmanager
from collections.abc import Generator, Iterable
from fileroute.models import ServiceType
from .base import BaseClient, ProfileValidator

if TYPE_CHECKING:
    from .googledrive import GoogleDriveClient
    from .sharepoint import SharePointClient
    from .s3 import S3Client

    Client = GoogleDriveClient | SharePointClient | S3Client
else:
    # Preserve lazy SDK imports when inspecting the return annotation.
    Client = BaseClient


def client_class_for(service_type: ServiceType) -> type[Client]:
    """Select a client class without constructing it or authenticating."""
    if service_type is ServiceType.GOOGLE_DRIVE:
        from .googledrive import GoogleDriveClient

        return GoogleDriveClient
    if service_type is ServiceType.SHAREPOINT:
        from .sharepoint import SharePointClient

        return SharePointClient
    if service_type is ServiceType.S3:
        from .s3 import S3Client

        return S3Client
    raise ValueError(f"Expected a resolved ServiceType, got {service_type!r}")


ClientT = TypeVar("ClientT", bound=BaseClient)


class ClientResolver(Protocol):
    """Return a borrowed client of the requested class for the active context."""

    def __call__(
        self, provider: type[ClientT], profile: str | None = None
    ) -> ClientT: ...


@contextmanager
def managed_clients(
    *,
    preflight: Iterable[tuple[type[BaseClient], str | None]] = (),
    validate_profile: ProfileValidator | None = None,
) -> Generator[ClientResolver, None, None]:
    """Preflight requested clients, then share one per class and profile until exit."""
    clients: dict[tuple[type[BaseClient], str | None], BaseClient] = {}
    closed = False

    def get_client(provider: type[ClientT], profile: str | None = None) -> ClientT:
        if closed:
            raise RuntimeError("Client scope is closed")
        key = provider, profile
        if key not in clients:
            client = provider.open(profile, validate_profile=validate_profile)
            stack.callback(client.close)
            clients[key] = client
        return cast(ClientT, clients[key])

    with ExitStack() as stack:
        try:
            for key in preflight:
                get_client(*key)
            yield get_client
        finally:
            closed = True
            clients.clear()


__all__ = ["client_class_for", "managed_clients", "ClientResolver"]
