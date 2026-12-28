from __future__ import annotations

import mimetypes
import re
from contextlib import closing
from pathlib import Path
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import Any, Self
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from botocore.exceptions import ClientError

from fileroute.clients._publication import BoundUpload
from fileroute.clients.base import BaseClient
from fileroute.item import ServiceItem
from fileroute.models import Location, ServiceType
from fileroute.resolution import ResolvedLocation, relative_path, source_address


def _parse_s3_source_url(
    source_url: str, *, allow_empty_key: bool = False, legacy: bool = False
) -> tuple[str, str]:
    """Parse an S3 URL into bucket/key.

    Returns ``(bucket, key)`` where ``bucket`` is the S3 bucket name and ``key``
    is the object key or prefix (possibly empty when ``allow_empty_key`` is set).
    Set ``allow_empty_key=True`` for bucket-root directory locators.
    """
    parsed = urlsplit(source_url)
    scheme = parsed.scheme.lower()
    path = parsed.path.lstrip("/") if legacy else parsed.path.removeprefix("/")
    if not legacy and scheme == "s3" and ("?" in source_url or "#" in source_url):
        raise ValueError(
            "S3 source URI cannot contain a query or fragment; percent-encode key delimiters"
        )
    if not legacy and "#" in source_url:
        raise ValueError("S3 source URI cannot contain a fragment; use %23 in the key")
    if not legacy and any(
        name == "versionId"
        for name, _ in parse_qsl(parsed.query, keep_blank_values=True)
    ):
        raise ValueError(
            "S3 versionId URLs are not supported; use a current object URI"
        )
    if not legacy and re.search(r"[\x00-\x20\x7f]", source_url):
        raise ValueError("Percent-encode spaces and control characters in an S3 URI")

    if scheme == "s3":
        bucket = parsed.netloc
        key = path
    elif scheme in {"http", "https"}:
        host = (parsed.hostname or "").lower()
        if not host.endswith(".amazonaws.com"):
            raise ValueError(f"Unsupported S3 URL host: {parsed.netloc}")
        if host == "s3.amazonaws.com" or host.startswith("s3."):
            parts = path.split("/", 1)
            bucket = parts[0] if parts else ""
            key = parts[1] if len(parts) > 1 else ""
        elif ".s3." in host or host.endswith(".s3.amazonaws.com"):
            bucket = host.split(".s3", 1)[0]
            key = path
        else:
            raise ValueError(f"Unsupported S3 URL host: {parsed.netloc}")
    else:
        raise ValueError(f"Unsupported URL scheme for S3 source: {parsed.scheme}")

    if not bucket or (
        not legacy and (parsed.username or parsed.password or parsed.port)
    ):
        raise ValueError(f"Could not parse bucket from source URL: {source_url}")
    if not legacy:
        if re.search(r"%(?![0-9A-Fa-f]{2})", key):
            raise ValueError(
                "Invalid percent escape in S3 URI; use %25 for a literal percent"
            )
        key = unquote(key, errors="strict")
    if not allow_empty_key and not key:
        raise ValueError(f"Could not parse key from source URL: {source_url}")
    return bucket, key


def _s3_uri(bucket: str, key: str) -> str:
    return f"s3://{bucket}/{quote(key, safe='/')}" if key else f"s3://{bucket}"


def _s3_id(value: str) -> tuple[str, str]:
    bucket, separator, key = value.partition(":")
    if not separator or not bucket or any(char in bucket for char in " /?#@"):
        raise ValueError(f"Invalid S3 serviceId: {value!r}; expected bucket:key")
    return bucket, key


class S3Client(BaseClient):
    service_type = ServiceType.S3

    def __init__(self, *, client: Any, owns_client: bool = False) -> None:
        self._owns_client = owns_client
        self.client = client

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    @classmethod
    def _open_default(cls, *, interactive: bool) -> Self:
        from fileroute.auth.profiles import _aws_session

        return cls(client=_aws_session(None).client("s3"), owns_client=True)

    def get_by_url(self, url: str) -> "S3Item":
        bucket, key = _parse_s3_source_url(url, allow_empty_key=True)
        return self.get_from_path(bucket=bucket, key=key)

    @classmethod
    def recognizes_url(cls, url: str) -> bool:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        return bool(host) and (
            parsed.scheme == "s3"
            or (
                parsed.scheme in {"http", "https"}
                and host.endswith(".amazonaws.com")
                and (
                    host == "s3.amazonaws.com"
                    or host.startswith("s3.")
                    or ".s3." in host
                    or host.endswith(".s3.amazonaws.com")
                )
            )
        )

    @classmethod
    def parse_location(
        cls, location: Location, *, source: bool = False
    ) -> ResolvedLocation:
        if source:
            if location.service_id is not None:
                bucket, key = _s3_id(location.service_id)
            else:
                path = location.target_path()
                if cls.recognizes_url(path):
                    bucket, key = _parse_s3_source_url(path, allow_empty_key=True)
                elif location.bucket:
                    bucket, key = _s3_id(f"{location.bucket}:{path}")
                else:
                    raise ValueError(f"S3 path requires bucket: {path!r}")
            kind = location.entity_type
            if kind not in {"File", "Directory", "Container"}:
                kind = "Directory" if not key or key.endswith("/") else "File"
            if kind in {"Container", "Directory"}:
                if key and not key.endswith("/"):
                    raise ValueError(
                        "S3 directory source needs a bucket root or a prefix ending with '/'"
                    )
            if kind == "File" and not key:
                raise ValueError("S3 file source requires an object key")
            return ResolvedLocation(
                ServiceType.S3, key, entity_type=kind, context={"bucket": bucket}
            )

        bucket, key = cls._target_bucket_key(location, exact_file=False)
        return ResolvedLocation(ServiceType.S3, key, context={"bucket": bucket})

    @classmethod
    def _target_bucket_key(
        cls, location: Location, *, exact_file: bool
    ) -> tuple[str, str]:
        """Resolve the literal target key used by both the offline plan and the SDK."""
        if (
            location.bucket
            and location.path == location.remote_path
            and location.remote_path is not None
        ):
            key = location.remote_path
            if exact_file and (
                not key
                or key.endswith("/")
                or location.entity_type in {"Directory", "Container"}
            ):
                raise ValueError("S3 upload requires an exact object key")
            return location.bucket, key
        path = location.target_path()
        parsed = urlsplit(path)
        if cls.recognizes_url(path):
            bucket, key = _parse_s3_source_url(path, allow_empty_key=True, legacy=True)
        elif location.bucket and not parsed.scheme:
            bucket, key = location.bucket, path
        else:
            raise ValueError(
                f"S3 target requires an S3 URL or a bucket-scoped path: {path!r}"
            )
        normalized = relative_path(key)
        if key.endswith("/") and normalized:
            normalized += "/"
        if exact_file and (
            location.entity_type in {"Directory", "Container"}
            or "?" in path
            or "#" in path
            or parsed.path.startswith("//")
            or not key
            or key.endswith("/")
            or key != normalized
        ):
            raise ValueError(f"S3 upload requires an exact object key: {path!r}")
        if location.service_id:
            id_bucket, separator, id_key = location.service_id.partition(":")
            expected_key = normalized if exact_file else normalized.strip("/")
            actual_key = id_key if exact_file else id_key.strip("/")
            if not separator or id_bucket != bucket or actual_key != expected_key:
                raise ValueError(
                    f"serviceId {location.service_id!r} conflicts with S3 location {path!r}"
                )
        return bucket, normalized

    def get_from_id(self, item_id: str, *, entity_type: str | None = None) -> "S3Item":
        bucket, key = _s3_id(item_id)
        return self.get_from_path(bucket=bucket, key=key, entity_type=entity_type)

    def download_object(self, bucket: str, key: str, destination: Path) -> None:
        """Fetch a literal inventory key directly. Adopt bytes only on success."""
        if not bucket or not key:
            raise ValueError("Expected a bucket and literal object key")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as folder:
            staged = Path(folder) / "object"
            # A managed download may issue a preliminary HEAD for multipart planning.
            with closing(
                self.client.get_object(Bucket=bucket, Key=key)["Body"]
            ) as body:
                with staged.open("wb") as stream:
                    copyfileobj(body, stream)
            staged.replace(destination)

    @classmethod
    def _validate_upload(
        cls, target: Location, relative: Path | None, payload: Path | None
    ) -> None:
        if relative is not None:
            raise ValueError("S3 push requires explicit file targets")
        if cls._target_bucket_key(target, exact_file=True) != (
            target.bucket,
            target.remote_path,
        ):
            raise ValueError("S3 target disagrees with its resolved bucket or key")

    def _bind_upload(
        self, address: Location, relative: Path | None, boundaries: tuple[Location, ...]
    ) -> BoundUpload:
        # Bucket and literal prefix boundaries are known at planning time.
        return BoundUpload(address, None)

    def _upload(self, target: BoundUpload, payload: Path) -> "S3Item":
        """Upload bytes to an explicit S3 object key using the configured SDK client."""
        bucket, key = target.address.bucket, target.address.remote_path
        assert bucket and key
        mime_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
        self.client.upload_file(
            str(payload), bucket, key, ExtraArgs={"ContentType": mime_type}
        )
        return S3Item(client=self, bucket=bucket, key=key, is_directory=False)

    def get_item(self, location: Location) -> "S3Item":
        if (
            location.locate_by is not None
            or location.uri is not None
            or (
                location.remote_path is None
                and (location.path is None or location.bucket is not None)
            )
        ):
            address = source_address(location)
            if address is None or address.service_type != ServiceType.S3:
                raise ValueError("Expected an S3 source")
            location = address
        if location.service_id:
            return self.get_from_id(
                location.service_id, entity_type=location.entity_type
            )
        if location.bucket:
            return self.get_from_path(
                bucket=location.bucket,
                key=location.remote_path or "",
                entity_type=location.entity_type,
            )
        return self.get_by_url(location.target_path())

    def resolve_location(self, location: Location) -> ResolvedLocation:
        """Resolve target metadata using the unchanged target key rules."""
        if (
            location.uri
            or location.locate_by
            or (
                location.path
                and not location.remote_path
                and "://" not in location.path
                and not location.service_id
            )
        ):
            from fileroute.resolution import target_address

            location = target_address(location)
        if location.service_id:
            bucket, key = _s3_id(location.service_id)
        elif location.bucket:
            bucket, key = location.bucket, location.remote_path or ""
        else:
            bucket, key = _parse_s3_source_url(
                location.target_path(), allow_empty_key=True, legacy=True
            )
        item = self.get_from_path(
            bucket=bucket, key=key, entity_type=location.entity_type
        )
        if item.is_directory:
            item._verify_directory()
        return ResolvedLocation(
            ServiceType.S3,
            location.remote_path,
            item.id,
            "Directory" if item.is_directory else "File",
            {"bucket": item.bucket},
        )

    def get_from_path(
        self, *, bucket: str, key: str = "", entity_type: str | None = None
    ) -> "S3Item":
        if entity_type == "File":
            self.client.head_object(Bucket=bucket, Key=key)
            return S3Item(client=self, bucket=bucket, key=key, is_directory=False)
        if not key or key.endswith("/"):
            return S3Item(client=self, bucket=bucket, key=key, is_directory=True)

        try:
            self.client.head_object(Bucket=bucket, Key=key)
            return S3Item(client=self, bucket=bucket, key=key, is_directory=False)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"404", "NotFound", "NoSuchKey"}:
                prefix = key if key.endswith("/") else f"{key}/"
                response = self.client.list_objects_v2(
                    Bucket=bucket, Prefix=prefix, MaxKeys=1
                )
                if response.get("KeyCount", 0) > 0:
                    return S3Item(
                        client=self, bucket=bucket, key=prefix, is_directory=True
                    )
            raise

    def _list_objects(
        self, *, bucket: str, prefix: str = "", delimiter: str | None = None
    ) -> tuple[list[dict[str, Any]], list[str]]:
        contents: list[dict[str, Any]] = []
        prefixes: list[str] = []
        continuation_token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            params: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if delimiter is not None:
                params["Delimiter"] = delimiter
            if continuation_token:
                params["ContinuationToken"] = continuation_token
            response = self.client.list_objects_v2(**params)
            contents.extend(response.get("Contents", []))
            prefixes.extend(
                str(entry.get("Prefix", ""))
                for entry in response.get("CommonPrefixes", [])
                if entry.get("Prefix")
            )
            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")
            if not isinstance(continuation_token, str) or not continuation_token:
                raise ValueError(
                    f"Truncated S3 listing has no continuation token for {bucket}/{prefix}"
                )
            if continuation_token in seen_tokens:
                raise ValueError(
                    f"Repeated S3 continuation token for {bucket}/{prefix}"
                )
            seen_tokens.add(continuation_token)
        return contents, prefixes

    def resolve_descendant(
        self, *, bucket: str, parent_key: str, name: str
    ) -> "S3Item":
        prefix = (
            parent_key
            if parent_key.endswith("/") or not parent_key
            else f"{parent_key}/"
        )
        return self.get_from_path(bucket=bucket, key=f"{prefix}{name}")

    def list_children(
        self, *, bucket: str, prefix: str
    ) -> tuple[list[dict[str, Any]], list[str]]:
        return self._list_objects(bucket=bucket, prefix=prefix, delimiter="/")

    def scan_descendants(self, *, bucket: str, prefix: str) -> list[dict[str, Any]]:
        contents, _ = self._list_objects(bucket=bucket, prefix=prefix)
        return contents


class S3Item(ServiceItem):
    def __init__(
        self, *, client: S3Client, bucket: str, key: str, is_directory: bool
    ) -> None:
        self.client = client
        self.bucket = bucket
        self.key = key
        self._is_directory = is_directory

    def require_descendant_of(self, root: ServiceItem) -> None:
        if (
            not isinstance(root, S3Item)
            or not root.is_directory
            or self.bucket != root.bucket
            or (root.key and not self.key.startswith(root.key.rstrip("/") + "/"))
        ):
            raise ValueError("Could not verify item within its named collection")

    def include_child(self, child: ServiceItem) -> bool:
        prefix = self.key.rstrip("/") + "/" if self.key else ""
        expected = prefix + child.name + ("/" if child.is_directory else "")
        if (
            not isinstance(child, S3Item)
            or child.bucket != self.bucket
            or child.key != expected
        ):
            raise ValueError(f"Invalid S3 key {child.path!r} below {self.path!r}")
        return True

    def move(self, new_parent_id: str) -> "S3Item":
        raise NotImplementedError("Moving S3 items is not implemented")

    @property
    def id(self) -> str:
        return f"{self.bucket}:{self.key}"

    @property
    def name(self) -> str:
        cleaned = self.key.rstrip("/")
        if not cleaned:
            return self.bucket
        return Path(cleaned).name

    @property
    def path(self) -> str:
        return self.key

    @property
    def service_type(self) -> ServiceType:
        return ServiceType.S3

    @property
    def source_url(self) -> str:
        return _s3_uri(self.bucket, self.key)

    @property
    def is_directory(self) -> bool:
        return self._is_directory

    def _verify_directory(self) -> None:
        if not self.key:
            self.client.client.head_bucket(Bucket=self.bucket)
        else:
            result = self.client.client.list_objects_v2(
                Bucket=self.bucket, Prefix=self.key, MaxKeys=1
            )
            if not result.get("KeyCount") and not result.get("Contents"):
                raise FileNotFoundError(f"S3 prefix not found: {self.source_url}")

    def source_metadata(self, source: Location | None = None) -> ResolvedLocation:
        if source is not None and self.is_directory:
            self._verify_directory()
        return ResolvedLocation(
            self.service_type,
            self.key or None,
            self.id,
            "Directory" if self.is_directory else "File",
            {"bucket": self.bucket},
            self.source_url,
        )

    @property
    def children(self) -> list["ServiceItem"]:
        if not self.is_directory:
            return []
        indexed = self._indexed_children()
        if indexed is not None:
            return indexed
        self.refresh(include_children=True)
        return self._indexed_children() or []

    def refresh(self, *, include_children: bool = True) -> "S3Item":
        if not self.is_directory:
            return self
        if not include_children:
            return self
        self._invalidate_traversal()

        prefix = self.key if self.key.endswith("/") or not self.key else f"{self.key}/"
        contents, prefixes = self.client.list_children(
            bucket=self.bucket, prefix=prefix
        )

        children: list[S3Item] = []
        for child_prefix in prefixes:
            if child_prefix and child_prefix != prefix:
                child_item = S3Item(
                    client=self.client,
                    bucket=self.bucket,
                    key=child_prefix,
                    is_directory=True,
                )
                children.append(child_item)

        for item in contents:
            child_key = str(item.get("Key", ""))
            if not child_key or child_key == prefix or child_key.endswith("/"):
                continue
            child_item = S3Item(
                client=self.client,
                bucket=self.bucket,
                key=child_key,
                is_directory=False,
            )
            children.append(child_item)

        self._cache_children(children)
        return self

    def _scan_descendants(self) -> list["ServiceItem"]:
        prefix = self.key if self.key.endswith("/") or not self.key else f"{self.key}/"
        contents = self.client.scan_descendants(bucket=self.bucket, prefix=prefix)
        items: dict[str, S3Item] = {}

        for entry in contents:
            key = str(entry.get("Key", ""))
            if not key or key == prefix or key.endswith("/"):
                continue
            relative = key[len(prefix) :] if prefix else key
            parts = [part for part in relative.split("/") if part]
            current = prefix
            parent: S3Item = self
            for part in parts[:-1]:
                current = f"{current}{part}/"
                directory = items.get(current)
                if directory is None:
                    directory = S3Item(
                        client=self.client,
                        bucket=self.bucket,
                        key=current,
                        is_directory=True,
                    )
                    directory._traversal_parent_id = str(parent.id)
                    items[current] = directory
                parent = directory
            file_item = S3Item(
                client=self.client, bucket=self.bucket, key=key, is_directory=False
            )
            file_item._traversal_parent_id = str(parent.id)
            items[key] = file_item
        return sorted(items.values(), key=lambda item: (item.path, item.name))

    def _resolve_children(self, name: str) -> list["ServiceItem"]:
        indexed = self._indexed_children()
        if indexed is not None:
            return [child for child in indexed if child.name == name]
        try:
            item = self.client.resolve_descendant(
                bucket=self.bucket, parent_key=self.key, name=name
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in {"404", "NotFound", "NoSuchKey"}:
                return []
            raise
        return [item]

    def download(self, target: str | Path) -> None:
        if self.is_directory:
            super().download(target)
            return
        target = Path(target)
        if target.is_dir():
            target = target / self.name
        self.client.download_object(self.bucket, self.key, target)


__all__ = ["S3Client", "S3Item"]
