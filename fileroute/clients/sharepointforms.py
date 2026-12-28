"""SharePoint list creation and default form configuration."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import unquote, urlparse
from uuid import UUID

from fileroute.clients.listform import Column, ListForm
from fileroute.clients.sharepoint import SharePointClient
from fileroute.clients.sharepointrest import SharePointConflict, SharePointRest
from fileroute.forms import FormSchema
from fileroute.models import Location, ServiceType


@dataclass(frozen=True)
class SharePointForms:
    """Reuse the built-in Title and bind one lookup to a same-site list GUID."""

    title_field: str
    lookup: str
    lookup_list: UUID | None = None

    def _path(self, target: Location) -> str:
        if (
            target.service_type != ServiceType.SHAREPOINT
            or target.entity_type != "Form"
            or not target.uri
            or target.source_locator()[0] != "uri"
        ):
            raise ValueError("A SharePoint form requires a list URI")
        if not self.lookup_list:
            raise ValueError("Bind a lookup library before provisioning")
        SharePointClient.parse_list_url(target.uri)
        list_path = unquote(urlparse(target.uri).path).rstrip("/")
        return list_path

    def _session(
        self, client: SharePointRest, schema: FormSchema, target: Location
    ) -> ListForm:
        path = self._path(target)
        if (
            client.target.origin != "https://" + urlparse(target.uri or "").netloc
            or client.target.site != path.rsplit("/Lists/", 1)[0]
            or client.target.list_path != path
        ):
            raise ValueError("Expected matching SharePoint site and list")
        return self.setup(client, schema)

    def create(
        self,
        client: SharePointRest,
        schema: FormSchema,
        target: Location,
        *,
        record: Callable[[str], None],
    ) -> str:
        """Allocate and configure an unbound list on a borrowed REST session."""
        if target.service_id:
            raise ValueError("Expected an unbound SharePoint list")
        return self._session(client, schema, target).provision(record=record)

    def verify(
        self, client: SharePointRest, schema: FormSchema, target: Location
    ) -> str:
        """Check a bound list, lookup, columns and layout without writing."""
        if not target.service_id:
            raise ValueError("Expected a bound SharePoint list")
        session = self._session(client, schema, target)
        key = str(UUID(target.service_id))
        if client.resolve(client.target.list_path, 0) != key:
            raise SharePointConflict("Bound list identity changed")
        existing = session.plan(key)
        if existing.columns or existing.previous != existing.layout:
            raise SharePointConflict("Bound form differs from the plan")
        return key

    def setup(
        self,
        client: SharePointRest,
        schema: FormSchema,
        *,
        extra: tuple[Column, ...] = (),
        layout: Callable[[str], dict] | None = None,
    ) -> ListForm:
        """Prepare a reviewable diff for existing list fields and the default item layout."""
        key = schema.discriminator["propertyName"]
        definitions, render = self._project(schema)
        columns = definitions + extra
        if len({c.name.casefold() for c in columns}) != len(columns):
            raise ValueError("Duplicate SharePoint column")
        return ListForm(client, columns, key, layout or render, self.lookup_list)

    def columns(self, schema: FormSchema) -> tuple[Column, ...]:
        """Map the respondent schema to field definitions shared by creation and repair."""
        return self._project(schema)[0]

    def _project(self, schema: FormSchema):
        branches = schema.branches()
        key = schema.discriminator["propertyName"]
        # Use the most complete variant's order for a single list layout.
        fields = max(
            branches.values(), key=lambda row: len(row.properties)
        ).properties.copy()
        for row in branches.values():
            for name, field in row.properties.items():
                if name != key and fields.setdefault(name, field) != field:
                    raise ValueError(f"Incompatible column definitions for {name}")
        if len({n.casefold() for n in fields}) != len(fields) or any(
            n.casefold() == "title" and n != self.title_field for n in fields
        ):
            raise ValueError("SharePoint field names overlap")
        if len({key, self.title_field, self.lookup} & fields.keys()) != 3:
            raise ValueError("Expected distinct choice, title and lookup fields")
        required = set.intersection(*(set(row.required) for row in branches.values()))

        result = []
        for name, field in fields.items():
            if name == key:
                kind = "Choice"
            elif name == self.lookup:
                kind = "Lookup"
            elif field.pattern or (name == self.title_field and field.maxLength > 255):
                raise ValueError("Expected a supported text or bound lookup field")
            else:
                kind = "Note" if field.maxLength > 255 else "Text"
            result.append(
                Column(
                    name,
                    kind,
                    field.description,
                    name in required,
                    tuple(branches) if name == key else (),
                    field.maxLength if kind == "Text" else None,
                    builtin_title=name == self.title_field,
                )
            )
        return tuple(result), lambda choice: self._layout(
            schema.title, branches, fields, required, choice
        )

    @staticmethod
    def _layout(title, branches, fields, required, choice):
        sections = [
            {"displayname": field.title, "fields": [name]}
            for name, field in fields.items()
        ]
        message = "'Choose an option.'"
        for kind, row in branches.items():
            hints = []
            for name, field in fields.items():
                if name not in required:
                    rule = (
                        "required"
                        if name in row.required
                        else "optional"
                        if name in row.properties
                        else "leave blank"
                    )
                    hints.append(f"{field.title} {rule}.")
            hint = " ".join(hints)
            if "'" in kind + hint:
                raise ValueError("Unsupported quote in conditional formatter")
            message = f"if([${choice}] == '{kind}', '{hint}', {message})"
        return {
            "headerJSONFormatter": {"elmType": "div", "txtContent": title},
            "bodyJSONFormatter": {"sections": sections},
            "footerJSONFormatter": {"elmType": "div", "txtContent": "=" + message},
        }

    def plan(self, schema: FormSchema, target: Location) -> dict:
        """Preview creation without opening a browser. The URL names the list."""
        list_path = self._path(target)
        definitions, render = self._project(schema)
        columns = []
        title = None
        for c in definitions:
            if c.builtin_title:
                title = {
                    "__metadata": {"type": "SP.FieldText"},
                    "Title": c.name,
                    "Required": c.required,
                    "Description": c.help,
                    "MaxLength": c.max_length,
                }
            else:
                columns.append(c.creation_body(str(self.lookup_list)))
        layout = render(schema.discriminator["propertyName"])
        return {
            "uri": target.uri,
            "serviceId": target.service_id,
            "create": None
            if target.service_id
            else SharePointRest.list_body(list_path, 0),
            "mergeTitle": title,
            "createFieldAsXml": columns,
            "mergeContentType": {
                "__metadata": {"type": "SP.ContentType"},
                "ClientFormCustomFormatter": json.dumps(layout),
            },
        }


__all__ = ["SharePointForms"]
