from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError
from expectations import required

from fileroute.clients.s3 import S3Client, S3Item
from fileroute.models import Location, ServiceType


def client_error(code: str = "404") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "not found"}}, "HeadObject")


class FakeS3Client:
    def __init__(
        self,
        *,
        head_objects: dict[tuple[str, str], dict[str, Any]] | None = None,
        head_errors: dict[tuple[str, str], ClientError] | None = None,
        lists: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> None:
        self.head_objects = head_objects or {}
        self.head_errors = head_errors or {}
        self.lists = lists or {}
        self.head_calls: list[dict[str, str]] = []
        self.list_calls: list[dict[str, Any]] = []
        self.download_calls: list[tuple[str, str]] = []

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        self.head_calls.append({"Bucket": Bucket, "Key": Key})
        lookup = (Bucket, Key)
        if lookup in self.head_errors:
            raise self.head_errors[lookup]
        if lookup in self.head_objects:
            return self.head_objects[lookup]
        raise client_error()

    def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.list_calls.append(kwargs)
        lookup = (kwargs["Bucket"], kwargs.get("Prefix", ""))
        return self.lists.get(lookup, {"KeyCount": 0})

    def get_object(self, *, Bucket, Key):
        self.download_calls.append((Bucket, Key))
        return {"Body": BytesIO(b"contents")}


def test_get_by_url_resolves_s3_object() -> None:
    fake_s3 = FakeS3Client(
        head_objects={("example-bucket", "path/file.csv"): {"ContentLength": 3}}
    )
    client = S3Client(client=fake_s3)

    item = client.get_by_url("s3://example-bucket/path/file.csv")

    assert item.bucket == "example-bucket"
    assert item.key == "path/file.csv"
    assert item.name == "file.csv"
    assert item.path == "path/file.csv"
    assert item.source_url == "s3://example-bucket/path/file.csv"
    assert not item.is_directory


@pytest.mark.parametrize(
    "key", ["/group//./report?#100%+:literal%2F.csv", "group/marker/"]
)
def test_exported_source_round_trips_through_each_locator(tmp_path, key):
    fake = FakeS3Client(head_objects={("example-bucket", key): {}})
    client = S3Client(client=fake)
    observed = required(
        S3Item(client=client, bucket="example-bucket", key=key, is_directory=False)
        .to_catalog()
        .sources
    )["source"]
    assert observed.path == key
    if "?" in key:
        assert (
            observed.uri
            == "s3://example-bucket//group//./report%3F%23100%25%2B%3Aliteral%252F.csv"
        )

    for locator in (
        Location(uri=observed.uri, entityType="File"),
        Location(
            path=observed.path,
            bucket="example-bucket",
            serviceType=ServiceType.S3,
            entityType="File",
        ),
        Location(
            serviceId=observed.service_id, serviceType=ServiceType.S3, entityType="File"
        ),
    ):
        item = client.get_item(locator)
        item.download(tmp_path / "download.csv")
        assert item.id == f"example-bucket:{key}"
    assert fake.head_calls == [{"Bucket": "example-bucket", "Key": key}] * 3
    assert [call[:2] for call in fake.download_calls] == [("example-bucket", key)] * 3
    assert not fake.list_calls


def test_file_source_does_not_fall_back_to_a_prefix():
    fake = FakeS3Client(lists={("example-bucket", "archive/"): {"KeyCount": 1}})
    with pytest.raises(ClientError):
        S3Client(client=fake).get_item(Location(uri="s3://example-bucket/archive"))
    assert fake.head_calls == [{"Bucket": "example-bucket", "Key": "archive"}]
    assert not fake.list_calls


def test_s3_item_move_is_explicitly_unsupported() -> None:
    client = S3Client(client=FakeS3Client())
    item = S3Item(
        client=client, bucket="example-bucket", key="file.csv", is_directory=False
    )

    with pytest.raises(NotImplementedError, match="Moving S3 items"):
        item.move("new-parent")


def test_get_by_url_resolves_bucket_root_as_directory() -> None:
    fake_s3 = FakeS3Client()
    client = S3Client(client=fake_s3)

    item = client.get_by_url("s3://example-bucket")

    assert item.bucket == "example-bucket"
    assert item.key == ""
    assert item.name == "example-bucket"
    assert item.source_url == "s3://example-bucket"
    assert item.is_directory
    assert fake_s3.head_calls == []
    assert fake_s3.list_calls == []


def test_get_by_url_resolves_trailing_slash_prefix_as_directory() -> None:
    fake_s3 = FakeS3Client()
    client = S3Client(client=fake_s3)

    item = client.get_by_url("s3://example-bucket/archive/")

    assert item.bucket == "example-bucket"
    assert item.key == "archive/"
    assert item.name == "archive"
    assert item.source_url == "s3://example-bucket/archive/"
    assert item.is_directory
    assert fake_s3.head_calls == []
    assert fake_s3.list_calls == []


def test_get_by_url_resolves_prefix_after_missing_object() -> None:
    missing = client_error()
    fake_s3 = FakeS3Client(
        head_errors={("example-bucket", "archive"): missing},
        lists={("example-bucket", "archive/"): {"KeyCount": 1}},
    )
    client = S3Client(client=fake_s3)

    item = client.get_by_url("s3://example-bucket/archive")

    assert item.bucket == "example-bucket"
    assert item.key == "archive/"
    assert item.is_directory
    assert fake_s3.list_calls == [
        {"Bucket": "example-bucket", "Prefix": "archive/", "MaxKeys": 1}
    ]


def test_client_get_from_path_resolves_object_key() -> None:
    fake_s3 = FakeS3Client(
        head_objects={("example-bucket", "path/file.csv"): {"ContentLength": 3}}
    )
    client = S3Client(client=fake_s3)

    item = client.get_from_path(bucket="example-bucket", key="path/file.csv")

    assert item.bucket == "example-bucket"
    assert item.path == "path/file.csv"
    assert not item.is_directory


def test_client_get_from_path_resolves_bucket_root() -> None:
    fake_s3 = FakeS3Client()
    client = S3Client(client=fake_s3)

    item = client.get_from_path(bucket="example-bucket")

    assert item.bucket == "example-bucket"
    assert item.path == ""
    assert item.is_directory


def test_get_by_url_propagates_missing_object_and_prefix() -> None:
    missing = client_error()
    fake_s3 = FakeS3Client(
        head_errors={("example-bucket", "missing.csv"): missing},
        lists={("example-bucket", "missing.csv/"): {"KeyCount": 0}},
    )
    client = S3Client(client=fake_s3)

    with pytest.raises(ClientError) as exc_info:
        client.get_by_url("s3://example-bucket/missing.csv")

    assert exc_info.value is missing
    assert fake_s3.list_calls == [
        {"Bucket": "example-bucket", "Prefix": "missing.csv/", "MaxKeys": 1}
    ]


def test_s3_item_children_are_loaded_from_prefix_listing() -> None:
    fake_s3 = FakeS3Client(
        lists={
            ("example-bucket", "archive/"): {
                "CommonPrefixes": [{"Prefix": "archive/nested/"}],
                "Contents": [
                    {"Key": "archive/"},
                    {"Key": "archive/file.txt"},
                    {"Key": "archive/marker/"},
                ],
            }
        }
    )
    client = S3Client(client=fake_s3)
    item = S3Item(
        client=client, bucket="example-bucket", key="archive/", is_directory=True
    )

    children = item.children

    assert [(child.path, child.is_directory) for child in children] == [
        ("archive/file.txt", False),
        ("archive/nested/", True),
    ]
    assert all(child.parent_id == item.id for child in children)
    assert all(child.parent is item for child in children)
    assert fake_s3.list_calls == [
        {"Bucket": "example-bucket", "Prefix": "archive/", "Delimiter": "/"}
    ]


def test_s3_item_download_uses_the_exact_key(tmp_path: Path) -> None:
    fake_s3 = FakeS3Client()
    client = S3Client(client=fake_s3)
    item = S3Item(
        client=client,
        bucket="example-bucket",
        key="archive/file.txt",
        is_directory=False,
    )

    item.download(target=tmp_path)

    assert fake_s3.download_calls == [("example-bucket", "archive/file.txt")]
    assert (tmp_path / "file.txt").read_bytes() == b"contents"


def test_s3_recursive_traversal_pages_and_synthesizes_directories() -> None:
    class PagingS3(FakeS3Client):
        def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
            self.list_calls.append(kwargs)
            if "ContinuationToken" not in kwargs:
                return {
                    "IsTruncated": True,
                    "NextContinuationToken": "page-2",
                    "Contents": [{"Key": "archive/nested/a.txt"}],
                }
            return {
                "IsTruncated": False,
                "Contents": [
                    {"Key": "archive/nested/deeper/b.txt"},
                    {"Key": "archive/marker/"},
                ],
            }

    fake_s3 = PagingS3()
    item = S3Item(
        client=S3Client(client=fake_s3),
        bucket="example-bucket",
        key="archive/",
        is_directory=True,
    )

    descendants = list(item.iter_items())
    assert [(child.path, child.is_directory) for child in descendants] == [
        ("archive/nested/", True),
        ("archive/nested/a.txt", False),
        ("archive/nested/deeper/", True),
        ("archive/nested/deeper/b.txt", False),
    ]
    by_path = {child.path: child for child in descendants}
    assert by_path["archive/nested/"].parent is item
    assert by_path["archive/nested/a.txt"].parent is by_path["archive/nested/"]
    assert by_path["archive/nested/deeper/"].parent is by_path["archive/nested/"]
    assert (
        by_path["archive/nested/deeper/b.txt"].parent
        is by_path["archive/nested/deeper/"]
    )
    assert fake_s3.list_calls == [
        {"Bucket": "example-bucket", "Prefix": "archive/"},
        {
            "Bucket": "example-bucket",
            "Prefix": "archive/",
            "ContinuationToken": "page-2",
        },
    ]


def test_s3_push_preserves_the_exact_object_key_and_profile(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from pydantic import ValidationError

    from fileroute.clients import managed_clients
    from fileroute.models import Catalog, Location, Resource
    from fileroute.transfer import plan_push, push

    local = tmp_path / "schema.json"
    local.write_text("{}\n")
    authored = Location(path="s3://bucket/schemas/v%20.json", authProfile="writer")
    catalog = Catalog(
        resources={"schema": Resource(path=local.name, targets={"archive": authored})}
    )
    sdk = Mock()
    factory = Mock(return_value=S3Client(client=sdk, owns_client=True))
    monkeypatch.setattr(S3Client, "open", factory)
    plan = plan_push(catalog, root=tmp_path)
    authored.path = "s3://other/key"
    authored.auth_profile = "other"
    for field in ("path", "remote_path", "bucket", "auth_profile"):
        with pytest.raises(ValidationError, match="frozen"):
            setattr(plan[0].location, field, "other")
    factory.assert_not_called()

    payloads = []

    def capture(filename, bucket, key, ExtraArgs):
        assert Path(filename) != local
        payloads.append((Path(filename).read_bytes(), bucket, key, ExtraArgs))

    sdk.upload_file.side_effect = capture

    with managed_clients() as get_client:
        get_client(S3Client, "writer")
        resolve = Mock(wraps=get_client)
        (receipt,) = push(plan, profile="unused", get_client=resolve)
        resolve.assert_called_once_with(S3Client, "writer")
        assert receipt.destination == "s3://bucket/schemas/v%20.json"
        sdk.close.assert_not_called()
        factory.assert_called_once_with("writer", validate_profile=None)
    assert payloads == [
        (b"{}\n", "bucket", "schemas/v%20.json", {"ContentType": "application/json"})
    ]
    sdk.close.assert_called_once()


@pytest.mark.parametrize(
    "target",
    [
        "s3://bucket/",
        "s3://bucket/prefix/",
        "s3://bucket/a//b",
        "s3://bucket/a?versionId=1",
    ],
)
def test_s3_push_rejects_ambiguous_keys_before_authentication(
    tmp_path, monkeypatch, target
):
    from fileroute.descriptor import save
    from fileroute.models import Catalog, Resource
    from fileroute.transfer import plan_push

    (tmp_path / "input").write_bytes(b"input")
    descriptor = tmp_path / "catalog.yaml"
    save(
        Catalog(
            resources={
                "item": Resource(
                    path="input", targets={"archive": Location(path=target)}
                )
            }
        ),
        descriptor,
    )
    monkeypatch.setattr(
        S3Client,
        "open",
        lambda profile=None, **kw: pytest.fail("authenticated during planning"),
    )
    with pytest.raises(ValueError):
        plan_push(descriptor, root=tmp_path)


@pytest.mark.parametrize("error", [None, FileNotFoundError, ConnectionError])
def test_exact_download_stages_literal_inventory_key(tmp_path, error):
    class Body(BytesIO):
        def read(self, size=-1, /):
            if error and self.tell():
                raise error
            return super().read(size)

    class Store:
        def get_object(self, *, Bucket, Key):
            assert (Bucket, Key) == ("bucket", "one two/%20")
            if error is FileNotFoundError:
                raise error
            return {"Body": Body(b"new")}

    destination = tmp_path / "output"
    destination.write_bytes(b"old")
    client = S3Client(client=Store())
    if error:
        with pytest.raises(error):
            client.download_object("bucket", "one two/%20", destination)
    else:
        client.download_object("bucket", "one two/%20", destination)
    assert destination.read_bytes() == (b"old" if error else b"new")
    assert list(tmp_path.iterdir()) == [destination]
