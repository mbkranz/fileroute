import pytest
from fileroute.clients import managed_clients, client_class_for
from fileroute.clients.googledrive import GoogleDriveClient
from fileroute.clients.sharepoint import SharePointClient
from fileroute.clients.s3 import S3Client
from fileroute.models import ServiceType


@pytest.mark.parametrize(
    "service,expected",
    [
        (ServiceType.GOOGLE_DRIVE, GoogleDriveClient),
        (ServiceType.SHAREPOINT, SharePointClient),
        (ServiceType.S3, S3Client),
    ],
)
def test_provider_selection_does_not_authenticate(service, expected, monkeypatch):
    monkeypatch.setattr(
        expected, "open", lambda *args, **kw: pytest.fail("authenticated")
    )
    assert client_class_for(service) is expected
    assert expected.service_type is service


@pytest.mark.parametrize("invalid", ["googledrive", None])
def test_provider_requires_enum(invalid):
    with pytest.raises(ValueError, match="resolved ServiceType"):
        client_class_for(invalid)


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("profile", [None, "team"])
def test_auth_mode_is_explicit(monkeypatch, interactive, profile):
    monkeypatch.setattr(
        GoogleDriveClient, "_open_default", lambda *, interactive: interactive
    )
    monkeypatch.setattr(
        "fileroute.auth.profiles._open_profile",
        lambda name, provider, *, interactive, config_path, validate: interactive,
    )
    assert GoogleDriveClient.open(profile, interactive=interactive) is interactive


def test_scope_cannot_acquire_or_reuse_after_exit(monkeypatch):
    from unittest.mock import Mock

    acquire = Mock()
    monkeypatch.setattr(S3Client, "open", acquire)
    with managed_clients(preflight=[(S3Client, "one")]) as get_client:
        assert get_client(S3Client, "one") is acquire.return_value
    for profile in ("one", "two"):
        with pytest.raises(RuntimeError, match="closed"):
            get_client(S3Client, profile)
    acquire.assert_called_once()
    acquire.return_value.close.assert_called_once()


def test_scope_preserves_subclasses(monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import assert_type
    from unittest.mock import Mock

    class Archive(S3Client):
        pass

    session = Mock()
    monkeypatch.setattr("fileroute.auth.profiles.boto3.Session", lambda: session)
    sdk = session.client.return_value
    with managed_clients() as get_client:
        archive = assert_type(get_client(Archive), Archive)
        assert type(archive) is Archive
        assert get_client(Archive) is archive
        assert type(get_client(S3Client)) is S3Client
    assert sdk.close.call_count == 2


def test_rejected_profile_stops_before_credentials_and_closes_previous_clients(
    monkeypatch, tmp_path
):
    from unittest.mock import Mock
    from fileroute.auth.profiles import AuthProfile, save_profile

    monkeypatch.setenv("FILEROUTE_CONFIG_DIR", str(tmp_path))
    for name in ("reader", "writer"):
        save_profile(name, AuthProfile(provider=ServiceType.S3, aws_profile=name))
    session = Mock()
    monkeypatch.setattr("fileroute.auth.profiles.boto3.Session", session)

    def validate(name, profile):
        assert profile.aws_profile == name
        if name == "writer":
            raise ValueError("unapproved profile")

    with (
        pytest.raises(ValueError, match="unapproved profile"),
        managed_clients(
            preflight=[(S3Client, "reader"), (S3Client, "writer")],
            validate_profile=validate,
        ),
    ):
        pytest.fail("preflight should have stopped the operation")
    session.assert_called_once_with(profile_name="reader")
    session.return_value.client.return_value.close.assert_called_once_with()
