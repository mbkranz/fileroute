"""Form provisioning from a closed, discriminated JSON Schema subset."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal, Protocol, TypeVar

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from fileroute.descriptor import local_path, select
from fileroute.models import Catalog, Location, Resource, ServiceType

_Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")]


class _Question(BaseModel, extra="forbid"):
    type: Literal["string"]
    title: str
    description: str = ""
    const: str | None = None
    default: str | None = None
    pattern: str | None = None
    minLength: int = Field(default=0, ge=0)
    maxLength: int = Field(default=255, gt=0)


class _Variant(BaseModel, extra="forbid"):
    type: Literal["object"]
    additionalProperties: Literal[False]
    properties: dict[_Name, _Question]
    required: list[str]


class FormSchema(BaseModel):
    """Closed string variants. Omitted properties are forbidden on that path."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1)
    discriminator: dict[Literal["propertyName"], str]
    oneOf: list[_Variant] = Field(min_length=1)

    def branches(self) -> dict[str, _Variant]:
        """Index the input by discriminator value, rejecting ambiguous paths."""
        key = self.discriminator.get("propertyName")
        rows = {}
        for row in self.oneOf:
            if (
                key not in row.required
                or not set(row.required) <= row.properties.keys()
            ):
                raise ValueError("Expected a required discriminator and known fields")
            kind = row.properties[key].const
            if not kind or kind in rows:
                raise ValueError("Each branch needs a distinct discriminator constant")
            for name, q in row.properties.items():
                if (name != key and q.const is not None) or q.minLength > q.maxLength:
                    raise ValueError(f"Unsupported field constraints for {name}")
            rows[kind] = row
        return rows


class FormCreationUnconfirmed(RuntimeError):
    """Reconcile the recorded ID before retrying. Never infer ownership by name."""

    def __init__(self, service_id: str | None):
        super().__init__("Form creation unconfirmed. Reconcile before retrying.")
        self.service_id = service_id


def _checkpoint(record: Callable[[str], None], key: str) -> None:
    # The allocation is real even when the caller failed to persist its ID.
    try:
        record(key)
    except Exception:
        raise FormCreationUnconfirmed(key) from None


_Transport = TypeVar("_Transport", contravariant=True)


class FormProvisioner(Protocol[_Transport]):
    """Plan offline and explicitly create with a borrowed provider transport."""

    def create(
        self,
        client: _Transport,
        schema: FormSchema,
        target: Location,
        *,
        record: Callable[[str], None],
    ) -> str:
        """Record newly allocated identity before configuration. Verify bound targets read-only."""
        ...

    def plan(self, schema: FormSchema, target: Location) -> dict:
        """Return provider payloads and the bindings needed for readback."""
        ...


def form_source(
    catalog: Catalog, selector: str, *, root: Path
) -> tuple[FormSchema, dict[str, Location]]:
    """Read the selected respondent schema and its explicit authored destinations."""
    selection = select(catalog, selector)
    resource = selection.model
    if (
        not isinstance(resource, Resource)
        or resource.format != "jsonschema"
        or not selection.effective_path
        or not resource.targets
    ):
        raise ValueError(
            "Select a local jsonschema resource with explicit form targets"
        )
    path = local_path(selection.effective_path, root.resolve(), reject_symlinks=True)
    schema = FormSchema.model_validate_json(path.read_bytes())
    targets = {}
    for name, route in selection.targets.items():
        # Keep the authored destination alongside a confirmed serviceId.
        target = route.location
        if (
            not target
            or target.entity_type != "Form"
            or route.boundaries
            or target.service_type
            not in {ServiceType.GOOGLE_DRIVE, ServiceType.SHAREPOINT}
        ):
            raise ValueError(f"Expected an explicit, supported form target at {name}")
        targets[name] = target
    return schema, targets


def plan_forms(
    catalog: Catalog,
    selector: str,
    *,
    root: Path,
    providers: dict[ServiceType, FormProvisioner],
) -> dict[str, dict]:
    """Render all explicit targets without provider I/O."""
    schema, targets = form_source(catalog, selector, root=root)
    if any(t.service_type not in providers for t in targets.values()):
        raise ValueError("Missing form provider")
    return {
        name: providers[t.service_type].plan(schema, t) for name, t in targets.items()
    }


__all__ = [
    "FormCreationUnconfirmed",
    "form_source",
    "FormProvisioner",
    "FormSchema",
    "plan_forms",
]
