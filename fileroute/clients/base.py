from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, ClassVar, Self
from collections.abc import Callable, Mapping

from fileroute.models import Location, ServiceType

if TYPE_CHECKING:
    from fileroute.auth.profiles import AuthProfile
    from fileroute.item import ServiceItem
    from fileroute.resolution import ResolvedLocation

    ProfileValidator = Callable[[str, AuthProfile], None]
else:
    ProfileValidator = Callable[[str, object], None]


class BaseClient(ABC):
    """Contract for catalog providers. Native conditional writes stay provider-specific."""

    service_type: ClassVar[ServiceType]
    export_formats: ClassVar[Mapping[str, str]] = {}

    @staticmethod
    def _validate_payload(payload: Path) -> None:
        """Check prepared bytes when a provider imposes a payload limit."""

    def close(self) -> None:
        """Release owned transport resources; providers without any need no action.

        HTTP providers override this to close only sessions they create.
        Injected sessions remain caller-owned.
        """

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @classmethod
    def open(
        cls,
        profile: str | None = None,
        *,
        interactive: bool = False,
        config_path: Path | None = None,
        validate_profile: ProfileValidator | None = None,
    ) -> Self:
        """Open an owned client. Only an explicit profile may use a config path."""
        if profile is None:
            if config_path is not None:
                raise ValueError("config_path requires a profile")
            return cls._open_default(interactive=interactive)
        from fileroute.auth.profiles import _open_profile

        return _open_profile(
            profile,
            cls,
            config_path=config_path,
            interactive=interactive,
            validate=validate_profile,
        )

    @classmethod
    @abstractmethod
    def _open_default(cls, *, interactive: bool) -> Self:
        raise NotImplementedError

    @abstractmethod
    def get_by_url(self, url: str) -> ServiceItem:
        raise NotImplementedError

    @classmethod
    def recognizes_url(cls, url: str) -> bool:
        return False

    @classmethod
    @abstractmethod
    def parse_location(
        cls, location: "Location", *, source: bool = False
    ) -> "ResolvedLocation":
        raise NotImplementedError

    @abstractmethod
    def get_item(self, location: "Location") -> ServiceItem:
        raise NotImplementedError

    @abstractmethod
    def resolve_location(self, location: "Location") -> "ResolvedLocation":
        raise NotImplementedError


__all__ = ["BaseClient", "ProfileValidator"]
