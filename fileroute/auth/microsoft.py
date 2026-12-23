from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
from typing import Any, Callable, Sequence

import msal
from requests import RequestException

from fileroute.exceptions import GraphAuthError
from fileroute.auth.token_store import atomic_private_write, private_file_lock

DEFAULT_MICROSOFT_GRAPH_SCOPES = ("https://graph.microsoft.com/.default",)
_LOGIN_REQUIRED_ERRORS = frozenset({
    "consent_required", "interaction_required", "invalid_grant", "login_required",
})


class MicrosoftCacheError(GraphAuthError):
    """A local Microsoft cache must be cleared before authenticating again."""


class MicrosoftRefreshError(GraphAuthError):
    """A silent acquisition failure that browser login would not resolve."""


def normalize_microsoft_scopes(
    scopes: Sequence[str] | str | None,
    *,
    default: Sequence[str] = DEFAULT_MICROSOFT_GRAPH_SCOPES,
) -> list[str]:
    if scopes is None:
        return list(default)
    if isinstance(scopes, str):
        normalized = [scope.strip() for scope in scopes.split(",") if scope.strip()]
        return normalized or list(default)
    normalized = [scope for scope in scopes if scope]
    return normalized or list(default)


def _extract_access_token(result: dict[str, object]) -> str:
    token = result.get("access_token")
    if isinstance(token, str) and token:
        return token
    raise GraphAuthError(
        "Microsoft token acquisition failed. Check credentials and application permissions."
    )


def _load_cache(path: Path) -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    if path.exists():
        try:
            serialized = path.read_text(encoding="utf-8")
            entries = json.loads(serialized)
            if not isinstance(entries, dict) or any(
                not isinstance(category, dict)
                or any(not isinstance(entry, dict) for entry in category.values())
                for category in entries.values()
            ):
                raise ValueError("Invalid MSAL cache structure.")
            cache.deserialize(serialized)
        except (ValueError, OSError):
            raise MicrosoftCacheError(
                "Cannot read the Microsoft token cache. Clear the cached session and log in again."
            ) from None
    return cache


def _acquire_cached_token(
    cache: msal.SerializableTokenCache,
    cache_path: Path | None,
    acquire: Callable[[], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Keep cache reload, MSAL acquisition, and persistence in one locked scope."""
    lock = private_file_lock(cache_path) if cache_path is not None else nullcontext()
    with lock:
        if cache_path is not None:
            cache.deserialize(_load_cache(cache_path).serialize())
        result = acquire()
        if cache_path is not None and cache.has_state_changed:
            atomic_private_write(cache_path, cache.serialize())
        return result


class MicrosoftAuth:
    """Microsoft access-token holder with named constructors for each auth mode.

    The primary entry points are the ``from_*`` class methods. The
    ``__init__`` constructor accepts a raw access token string and acts as a
    low-level escape hatch (e.g. for tests).

    Usage::

        # App-only (client credentials) – most common for server-side automation
        auth = MicrosoftAuth.from_app_only(tenant_id, client_id, client_secret)

        # Delegated (interactive browser login)
        auth = MicrosoftAuth.from_delegated(tenant_id, client_id)

        # Read mode + credentials from environment variables / .env file
        auth = MicrosoftAuth.from_settings()
    """

    def __init__(self, access_token: str) -> None:
        """Low-level escape hatch: supply a raw access token directly."""
        self._access_token = access_token
        self.app_only = False
        self._token_provider: Callable[[], str] | None = None

    # ------------------------------------------------------------------
    # Named constructors
    # ------------------------------------------------------------------

    @classmethod
    def from_app_only(
        cls,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        scopes: Sequence[str] | str | None = None,
        *,
        cache_path: Path | None = None,
    ) -> "MicrosoftAuth":
        """Build renewable app-only auth; MSAL checks its cache on acquisition."""
        if not client_secret:
            raise GraphAuthError(
                "client_secret is required for Microsoft app_only mode."
            )
        normalized_scopes = normalize_microsoft_scopes(scopes)
        authority = f"https://login.microsoftonline.com/{tenant_id}"
        cache = msal.SerializableTokenCache()
        app = msal.ConfidentialClientApplication(
            client_id=client_id,
            client_credential=client_secret,
            authority=authority,
            token_cache=cache,
        )

        def acquire() -> str:
            result = _acquire_cached_token(
                cache,
                cache_path,
                lambda: app.acquire_token_for_client(scopes=normalized_scopes),
            )
            return _extract_access_token(result or {})

        auth = cls(acquire())
        auth.app_only = True
        auth._token_provider = acquire
        return auth

    @classmethod
    def from_delegated(
        cls,
        tenant_id: str,
        client_id: str,
        scopes: Sequence[str] | str | None = None,
        *,
        cache_path: Path | None = None,
        interactive: bool = True,
    ) -> "MicrosoftAuth":
        """Acquire silently from a persistent MSAL cache before optional consent.

        The default preserves legacy interactive callers. Named profiles pass
        ``interactive=False`` for transfers. Cache reads and refresh writes are
        locked, but the browser login runs without holding a filesystem lock.
        See Microsoft's MSAL Python token-cache serialization guidance.
        """
        normalized_scopes = normalize_microsoft_scopes(scopes)
        authority = f"https://login.microsoftonline.com/{tenant_id}"
        cache = msal.SerializableTokenCache()
        app = msal.PublicClientApplication(
            client_id, authority=authority, token_cache=cache
        )

        account_id: str | None = None

        def cached_account() -> dict[str, Any] | None:
            try:
                accounts = app.get_accounts()
                account = accounts[0] if accounts else None
                current_id = account["home_account_id"] if account is not None else None
            except (KeyError, TypeError):
                raise MicrosoftCacheError(
                    "Cannot read the Microsoft token cache. Clear the cached session and log in again."
                ) from None
            if len(accounts) > 1:
                raise MicrosoftCacheError(
                    "The Microsoft token cache contains multiple accounts. "
                    "Clear the cached session before signing in."
                )
            if account is not None and account_id not in (None, current_id):
                raise MicrosoftCacheError(
                    "The Microsoft token cache contains a different account. "
                    "Start a new command to use that session, or clear the cache to switch accounts."
                )
            return account

        def silent_result() -> dict[str, Any] | None:
            nonlocal account_id
            account = cached_account()
            if account is None:
                return None
            account_id = account["home_account_id"]
            try:
                result = app.acquire_token_silent_with_error(
                    normalized_scopes, account=account
                )
            except RequestException:
                raise MicrosoftRefreshError(
                    "Could not reach Microsoft to refresh the session. Check connectivity and retry."
                ) from None
            error = result.get("error") if result else None
            if error in ("server_error", "temporarily_unavailable"):
                raise MicrosoftRefreshError(
                    "Microsoft is temporarily unable to refresh the session. Retry shortly."
                )
            if error and error not in _LOGIN_REQUIRED_ERRORS:
                raise MicrosoftRefreshError(
                    "Microsoft could not refresh the session. Check the Entra application and permissions."
                )
            return result

        def require_silent_token(result: dict[str, Any] | None) -> str:
            if result and "access_token" in result:
                return _extract_access_token(result)
            raise GraphAuthError(
                "No usable cached Microsoft login. Run 'fileroute auth login sharepoint --profile NAME'."
            )

        def acquire() -> str:
            return require_silent_token(
                _acquire_cached_token(cache, cache_path, silent_result)
            )

        result = _acquire_cached_token(cache, cache_path, silent_result)
        if result and "access_token" in result:
            token = _extract_access_token(result)
        elif not interactive:
            token = require_silent_token(result)
        else:
            before_login = json.loads(cache.serialize())
            result = app.acquire_token_interactive(scopes=normalized_scopes)
            token = _extract_access_token(result)
            account = cached_account()
            if account is not None:
                account_id = account["home_account_id"]
            if cache_path is not None:
                with private_file_lock(cache_path):
                    # Keep concurrent changes and add only entries written by this login.
                    latest = json.loads(_load_cache(cache_path).serialize())
                    if before_login.get("Account") and not latest:
                        raise MicrosoftRefreshError(
                            "The Microsoft session was cleared during sign-in. Run the login command again."
                        )
                    for category, entries in json.loads(cache.serialize()).items():
                        previous = before_login.get(category, {})
                        latest.setdefault(category, {}).update({
                            key: entry
                            for key, entry in entries.items()
                            if entry != previous.get(key)
                        })
                    serialized = json.dumps(latest)
                    cache.deserialize(serialized)
                    cached_account()
                    atomic_private_write(cache_path, serialized)
        auth = cls(token)
        auth._token_provider = acquire
        return auth

    @classmethod
    def from_settings(cls, config: object | None = None) -> "MicrosoftAuth":
        """Build from environment variables or a :class:`~fileroute.auth.settings.MicrosoftAuthConfig`.

        When *config* is ``None`` the settings are read from the environment
        (and any ``.env`` file in the working directory).
        """
        from fileroute.auth.settings import MicrosoftAuthConfig

        resolved: MicrosoftAuthConfig = (
            config if config is not None else MicrosoftAuthConfig()
        )  # type: ignore[assignment]
        return resolved.to_auth()

    # ------------------------------------------------------------------
    # Runtime helpers
    # ------------------------------------------------------------------

    @property
    def access_token(self) -> str:
        """The most recently acquired Bearer token, without performing I/O."""
        return self._access_token

    def get_access_token(self) -> str:
        """Acquire a usable token through MSAL without interactive login.

        MSAL owns expiry and renewal decisions. Named constructors retain their
        MSAL application and reload the private cache when configured. Raw-token
        instances have no credential source and return their supplied token.
        See Microsoft's MSAL Python token-acquisition guidance.
        """
        if self._token_provider is not None:
            self._access_token = self._token_provider()
        return self._access_token


__all__ = ["MicrosoftAuth", "MicrosoftCacheError", "MicrosoftRefreshError"]
