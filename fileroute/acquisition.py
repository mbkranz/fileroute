"""Stage and verify acquired bytes and plan reuse of caller-owned content."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from fileroute.clients.googledrive import (
    DriveEffectUnconfirmed,
    FOLDER_MIME,
    GDriveApiFile,
    GoogleDriveClient,
    MoveResult,
    SourceObservation,
    checked_move,
    ensure_reserved_binary,
    observe_drive,
)
from fileroute.descriptor import local_path
from fileroute.discovery import DiscoveryObservation, _observed_identity
from fileroute.models import ServiceType
from fileroute.transfer import _file_sha256


def discovered_drive_file(row: DiscoveryObservation) -> SourceObservation:
    """Read a positive Drive listing observation without another API call."""
    data = row.metadata
    if (
        not row.observed
        or row.error
        or row.service_type != ServiceType.GOOGLE_DRIVE
        or not row.service_id
    ):
        raise ValueError("Expected a positive Google Drive file observation")
    if not all(
        data.get(key)
        for key in (
            "mimeType",
            "relativePath",
            "rootId",
            "sourceUrl",
            "name",
            "parents",
        )
    ):
        raise ValueError("Incomplete Drive discovery metadata")
    item = GDriveApiFile.model_validate({
        **data,
        "id": row.service_id,
        "webViewLink": data["sourceUrl"],
    })
    return SourceObservation._from_file(
        item, root_id=data["rootId"], relative_path=data["relativePath"], trashed=False
    )


_SHA256_PATTERN = "^[0-9a-f]{64}$"


class VerifiedReceipt(BaseModel):
    """A completed Drive acquisition, its exact local output and verification time."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    source: SourceObservation
    raw: Path
    sha256: str = Field(pattern=_SHA256_PATTERN)
    export_mime: str | None = None
    observed_at: datetime


def acquire_verified(
    client: GoogleDriveClient,
    expected: SourceObservation,
    destination: Path,
    *,
    export_mime: str | None = None,
) -> VerifiedReceipt:
    """Stage raw media or explicit native export and promote only after a second stable observation."""

    def inspect() -> SourceObservation:
        return observe_drive(client, expected.id, root_id=expected.root_id)

    if (
        expected.trashed
        or not expected.version
        or (expected.root_id and expected.relative_path is None)
    ):
        raise ValueError(
            "Verified acquisition requires a live, versioned source in scope"
        )
    if expected.mime_type == FOLDER_MIME or expected.mime_type.startswith(
        "application/vnd.google-apps."
    ) != bool(export_mime):
        raise ValueError(
            "Specify an export MIME type only for a native Workspace document"
        )
    local_path(str(destination.absolute()), destination.parent, reject_symlinks=True)
    if not expected.same_revision(inspect()):
        raise ValueError("Drive source changed before acquisition")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".fileroute-") as directory:
        staged = Path(directory) / "raw"
        if export_mime:
            client.export_file(
                expected.id, mime_type=export_mime, output_path=str(staged)
            )
        else:
            client.download_file(expected.id, output_path=str(staged))
        digest = _file_sha256(staged)
        if not expected.same_revision(inspect()) or (
            not export_mime and expected.checksum and expected.checksum != digest
        ):
            raise ValueError(
                "Drive source changed during acquisition or checksum verification failed"
            )
        staged.replace(destination)
    return VerifiedReceipt(
        source=expected,
        raw=destination,
        sha256=digest,
        export_mime=export_mime,
        observed_at=datetime.now(timezone.utc),
    )


class VerifiedContent(BaseModel):
    """Identity of previously verified raw bytes in a caller-verified durable store."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    service_type: ServiceType
    service_id: str
    drive_id: str | None = None
    version: str
    mime_type: str
    export_mime: str | None = None
    raw: Path | None = None
    sha256: str = Field(pattern=_SHA256_PATTERN)


class PullDecision(BaseModel):
    observation: DiscoveryObservation
    action: Literal["acquire", "reuse", "unavailable"]


def plan_incremental_pull(
    observations: list[DiscoveryObservation],
    *,
    verified: tuple[VerifiedContent, ...] = (),
    export_mime: str | None = None,
) -> list[PullDecision]:
    """Plan selected observations. Callers supply receipts only after verifying their raw artifact or durable pointer."""
    receipts = {}
    for row in verified:
        if row.service_type == ServiceType.SHAREPOINT and not row.drive_id:
            continue  # A legacy, unqualified receipt cannot identify a library item.
        identity = _observed_identity(row.service_type, row.drive_id, row.service_id)
        if identity in receipts:
            raise ValueError("Duplicate incremental pull identity")
        receipts[identity] = row
    decisions = []
    for row in observations:
        if (
            not row.observed
            or row.error
            or not row.service_id
            or "missing_from_scope" in row.statuses
        ):
            action = "unavailable"
        elif (
            row.service_type is not None
            and (row.service_type != ServiceType.SHAREPOINT or row.drive_id)
            and (
                receipt := receipts.get(
                    _observed_identity(row.service_type, row.drive_id, row.service_id)
                )
            )
            and receipt.version
            and receipt.version == row.metadata.get("version")
            and receipt.mime_type == row.metadata.get("mimeType")
            and receipt.export_mime == export_mime
            and (
                export_mime
                or not row.metadata.get("sha256Checksum")
                or receipt.sha256 == row.metadata["sha256Checksum"]
            )
        ):
            action = "reuse"
            if receipt.raw is not None:
                try:
                    if _file_sha256(receipt.raw) != receipt.sha256:
                        action = "acquire"
                except OSError:
                    action = "acquire"
        else:
            action = "acquire"
        decisions.append(PullDecision(observation=row, action=action))
    return decisions


__all__ = [
    "SourceObservation",
    "observe_drive",
    "discovered_drive_file",
    "VerifiedReceipt",
    "acquire_verified",
    "VerifiedContent",
    "PullDecision",
    "plan_incremental_pull",
    "DriveEffectUnconfirmed",
    "ensure_reserved_binary",
    "MoveResult",
    "checked_move",
]
