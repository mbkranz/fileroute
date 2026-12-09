from __future__ import annotations

from base64 import urlsafe_b64encode
from functools import partial
import json
from pathlib import Path

from click import unstyle
import msal
import pytest
from requests import Response
from typer.testing import CliRunner

from fileroute.auth.microsoft import MicrosoftAuth, MicrosoftCacheError
from fileroute.auth.token_store import private_file_lock
from fileroute.cli import app


_SCOPE = "https://graph.microsoft.com/Files.Read"


def _response(payload: dict, status: int = 200) -> Response:
    result = Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    result.headers["Content-Type"] = "application/json"
    return result


class _Microsoft:
    """Run real MSAL caching and grant code against synthetic browser and HTTP results."""

    def __init__(self) -> None:
        self.account = "user-a"
        self.refresh_error: str | None = None
        self.browser_logins: list[str] = []
        self.refresh_tokens: list[str] = []

    def _token_result(self, suffix: str, tenant: str) -> dict:
        identity = json.dumps({"uid": self.account, "utid": tenant}).encode()
        return {
            "access_token": f"synthetic-access-{suffix}",
            "refresh_token": f"synthetic-refresh-{suffix}",
            "client_info": urlsafe_b64encode(identity).decode().rstrip("="),
            "token_type": "Bearer",
            "expires_in": 3600,
        }

    def get(self, url: str, **kwargs) -> Response:
        if "/discovery/instance" in url:
            return _response({"metadata": [{"aliases": ["login.microsoftonline.com"]}]})
        authority, suffix = url.split("/v2.0/", maxsplit=1)
        assert suffix == ".well-known/openid-configuration", url
        return _response({
            "authorization_endpoint": f"{authority}/oauth2/v2.0/authorize",
            "token_endpoint": f"{authority}/oauth2/v2.0/token",
        })

    def post(self, url: str, data: dict, **kwargs) -> Response:
        assert data["grant_type"] == "refresh_token"
        self.refresh_tokens.append(data["refresh_token"])
        if self.refresh_error:
            return _response(
                {
                    "error": self.refresh_error,
                    "error_description": "synthetic provider error must stay private",
                },
                status=400,
            )
        tenant = url.split("/")[3]
        return _response({
            **self._token_result("rotated", tenant),
            "scope": data["scope"],
        })

    def make_client(self, constructor, client_id: str, **kwargs):
        client = constructor(client_id, http_client=self, **kwargs)

        def interactive(scopes, **_kwargs):
            self.browser_logins.append(self.account)
            tenant = client.authority.tenant
            payload = self._token_result(f"login-{len(self.browser_logins)}", tenant)
            client.token_cache.add({
                "client_id": client_id,
                "scope": scopes,
                "token_endpoint": client.authority.token_endpoint,
                "response": payload,
                "grant_type": "authorization_code",
            })
            return payload

        client.acquire_token_interactive = interactive
        return client


@pytest.fixture
def microsoft(monkeypatch: pytest.MonkeyPatch) -> _Microsoft:
    provider = _Microsoft()
    constructor = msal.PublicClientApplication
    monkeypatch.setattr(
        msal,
        "PublicClientApplication",
        lambda client_id, **kwargs: provider.make_client(
            constructor, client_id, **kwargs
        ),
    )
    return provider


@pytest.fixture
def cli(tmp_path: Path):
    config = tmp_path / "profiles.json"
    runner = CliRunner()

    def run(*args: str, succeeds: bool = True) -> str:
        result = runner.invoke(app, ["auth", *args, "--config", str(config)])
        assert (result.exit_code == 0) is succeeds, (result.output, result.exception)
        return unstyle(result.output)

    return config, run


def _configure(run, name: str = "work") -> None:
    run(
        "configure",
        name,
        "--provider",
        "sharepoint",
        "--mode",
        "delegated",
        "--tenant-id",
        "synthetic-tenant",
        "--client-id",
        "synthetic-client",
        "--host-url",
        "example.sharepoint.com",
        "--scope",
        _SCOPE,
    )


def _cache(config: Path, name: str = "work") -> Path:
    (path,) = config.parent.glob(f"tokens/*/{name}/*/microsoft.json")
    return path


def _expire_access_token(path: Path) -> None:
    cache = json.loads(path.read_text())
    for entry in cache["AccessToken"].values():
        entry["expires_on"] = "0"
    path.write_text(json.dumps(cache))


def test_named_cli_profile_persists_and_refreshes_msal_session(cli, microsoft):
    config, run = cli
    _configure(run)
    assert "auth login" in run("check", "--profile", "work", succeeds=False)
    assert microsoft.browser_logins == []

    login = run("login", "sharepoint", "--profile", "work")
    check = run("check", "--profile", "work")
    assert microsoft.browser_logins == ["user-a"]
    assert microsoft.refresh_tokens == []

    path = _cache(config)
    _expire_access_token(path)
    refresh = run("check", "--profile", "work")
    run("check", "--profile", "work")
    assert microsoft.browser_logins == ["user-a"]
    assert microsoft.refresh_tokens == ["synthetic-refresh-login-1"]
    assert "synthetic-refresh-rotated" in path.read_text()
    assert "synthetic-access-rotated" in path.read_text()
    for text in (config.read_text(), login, check, refresh):
        assert "synthetic-access-" not in text
        assert "synthetic-refresh-" not in text


def test_running_auth_keeps_its_original_account_after_logout_and_login(cli, microsoft):
    config, run = cli
    _configure(run)
    run("login", "sharepoint", "--profile", "work")
    auth = MicrosoftAuth.from_delegated(
        "synthetic-tenant",
        "synthetic-client",
        [_SCOPE],
        cache_path=_cache(config),
        interactive=False,
    )

    run("logout", "--profile", "work")
    microsoft.account = "user-b"
    run("login", "sharepoint", "--profile", "work")

    with pytest.raises(MicrosoftCacheError, match="different account"):
        auth.get_access_token()
    run("check", "--profile", "work")
    assert microsoft.refresh_tokens == []


def test_rejected_refresh_waits_for_explicit_login(cli, microsoft):
    config, run = cli
    _configure(run)
    run("login", "sharepoint", "--profile", "work")
    _expire_access_token(_cache(config))
    microsoft.refresh_error = "invalid_grant"

    error = run("check", "--profile", "work", succeeds=False)
    assert "auth login sharepoint --profile work" in error
    assert "synthetic provider error" not in error
    assert microsoft.refresh_tokens == ["synthetic-refresh-login-1"]
    assert microsoft.browser_logins == ["user-a"]

    run("login", "sharepoint", "--profile", "work")
    run("check", "--profile", "work")
    assert microsoft.browser_logins == ["user-a", "user-a"]


def test_temporary_refresh_failure_suggests_retry_without_opening_browser(
    cli, microsoft
):
    config, run = cli
    _configure(run)
    run("login", "sharepoint", "--profile", "work")
    _expire_access_token(_cache(config))
    microsoft.refresh_error = "temporarily_unavailable"

    for command in (("check",), ("login", "sharepoint")):
        error = run(*command, "--profile", "work", succeeds=False)
        assert "retry" in error.lower()
        assert "synthetic provider error" not in error
    assert microsoft.browser_logins == ["user-a"]
    assert microsoft.refresh_tokens

    microsoft.refresh_error = None
    run("check", "--profile", "work")
    assert microsoft.browser_logins == ["user-a"]


def test_logout_recovers_corrupt_cache_and_preserves_other_profile(cli, microsoft):
    config, run = cli
    _configure(run)
    _configure(run, "other")
    run("login", "sharepoint", "--profile", "work")
    run("login", "sharepoint", "--profile", "other")
    work_cache = _cache(config)
    other_cache = _cache(config, "other")
    original_settings = config.read_bytes()
    other_session = other_cache.read_bytes()
    work_cache.write_text("{synthetic malformed cache")

    for command in (("check",), ("login", "sharepoint")):
        error = run(*command, "--profile", "work", succeeds=False)
        assert "auth logout --profile work" in error
        assert "synthetic malformed cache" not in error
    assert microsoft.browser_logins == ["user-a", "user-a"]

    run("logout", "--profile", "work")
    assert not work_cache.exists()
    assert config.read_bytes() == original_settings
    assert other_cache.read_bytes() == other_session
    run("check", "--profile", "other")
    assert "auth login" in run("check", "--profile", "work", succeeds=False)
    run("login", "sharepoint", "--profile", "work")
    run("check", "--profile", "work")
    assert microsoft.browser_logins == ["user-a", "user-a", "user-a"]


def test_logout_reports_held_cache_lock(cli, microsoft, monkeypatch):
    config, run = cli
    _configure(run)
    run("login", "sharepoint", "--profile", "work")
    cache = _cache(config)
    monkeypatch.setattr(
        "fileroute.auth.profiles.private_file_lock",
        partial(private_file_lock, timeout=0),
    )

    with private_file_lock(cache):
        error = run("logout", "--profile", "work", succeeds=False)
        assert ".microsoft.json.lock" in error
        assert "Retry" in error
        assert cache.exists()
    run("logout", "--profile", "work")
    assert not cache.exists()


def test_login_with_different_account_preserves_existing_session(cli, microsoft):
    config, run = cli
    _configure(run)
    run("login", "sharepoint", "--profile", "work")
    path = _cache(config)
    cache = json.loads(path.read_text())
    cache["AccessToken"] = {}
    cache["RefreshToken"] = {}
    path.write_text(json.dumps(cache))
    original = path.read_bytes()
    microsoft.account = "user-b"

    error = run("login", "sharepoint", "--profile", "work", succeeds=False)
    assert "auth logout --profile work" in error
    assert path.read_bytes() == original
    assert microsoft.browser_logins == ["user-a", "user-b"]

    run("logout", "--profile", "work")
    run("login", "sharepoint", "--profile", "work")
    run("check", "--profile", "work")
    accounts = json.loads(_cache(config).read_text())["Account"].values()
    assert [account["home_account_id"] for account in accounts] == [
        "user-b.synthetic-tenant"
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant_id", "another-tenant"),
        ("client_id", "another-client"),
        ("scopes", ["https://graph.microsoft.com/Sites.Read.All"]),
    ],
)
def test_edited_microsoft_settings_get_a_separate_session(cli, microsoft, field, value):
    config, run = cli
    _configure(run)
    run("login", "sharepoint", "--profile", "work")
    original_cache = _cache(config)
    original_session = original_cache.read_bytes()
    settings = json.loads(config.read_text())
    settings["profiles"]["work"][field] = value
    config.write_text(json.dumps(settings))

    assert "auth login" in run("check", "--profile", "work", succeeds=False)
    assert microsoft.browser_logins == ["user-a"]
    assert microsoft.refresh_tokens == []
    assert original_cache.read_bytes() == original_session
    run("login", "sharepoint", "--profile", "work")
    run("check", "--profile", "work")
    assert microsoft.browser_logins == ["user-a", "user-a"]
    assert original_cache.read_bytes() == original_session
