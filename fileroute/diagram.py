"""Semantic graphs and dependency-free SVG rendering for Fileroute descriptors."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Any, TypedDict
from html import escape
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fileroute.descriptor import counterparts, load, resolve, walk
from fileroute.models import Catalog, CatalogLink, Location, Resource, ServiceType


@dataclass(frozen=True)
class DiagramNode:
    """One artifact, source, target, or unresolved catalog reference."""

    key: str
    label: str
    kind: str
    path: str | None = None
    service_type: ServiceType | None = None
    entity_type: str | None = None
    anchor: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    uri: str | None = None


@dataclass(frozen=True)
class DiagramEdge:
    """A semantic relationship between two descriptor nodes."""

    source: str
    target: str
    kind: str
    inherited_from: str | None = None


@dataclass(frozen=True)
class DescriptorGraph:
    """Provider-independent graph derived from one resolved descriptor."""

    nodes: tuple[DiagramNode, ...]
    edges: tuple[DiagramEdge, ...]


def _artifact_label(artifact: Catalog | Resource, fallback: str) -> str:
    return artifact.title or fallback or artifact.path or "Catalog"


def _location_label(location: Location) -> str:
    if location.service_type is not None:
        return location.service_type.value
    return "External" if location.uri is not None else "Local"


class _NodeDetails(TypedDict):
    anchor: str
    metadata: dict[str, Any]


def build_graph(catalog: Catalog) -> DescriptorGraph:
    """Project descriptor sources, artifacts, inherited targets, and nesting."""

    nodes: list[DiagramNode] = []
    edges: list[DiagramEdge] = []
    rows = {id(row.model): row for row in walk(catalog)}
    locations: dict[str, str] = {}
    anchor_counts: dict[str, int] = {}

    def node_details(
        model: Catalog | Resource | Location | CatalogLink,
        identity: str,
        name: str | None = None,
    ) -> _NodeDetails:
        # Anchors use semantic identity, while existing graph keys remain compatible.
        digest = sha256(identity.encode()).hexdigest()[:20]
        count = anchor_counts.get(digest, 0) + 1
        anchor_counts[digest] = count
        anchor = f"node-{digest}" + (f"-{count}" if count > 1 else "")
        metadata = model.model_dump(
            mode="json",
            by_alias=True,
            exclude_none=True,
            exclude={"resources", "catalogs", "sources", "targets"},
        )
        if name is not None:
            metadata["name"] = name
        return {"anchor": anchor, "metadata": metadata}

    def add_location(location: Location, kind: str, relative: str | None = None) -> str:
        identity = kind + json.dumps(
            location.model_dump(mode="json", by_alias=True), sort_keys=True
        )
        if relative:
            identity += ":" + relative
        if identity in locations:
            return locations[identity]
        key = f"{kind}:{len(locations) + 1}"
        locations[identity] = key
        label = _location_label(location)
        locator = (
            location.target_path() if kind == "target" else location.source_locator()[1]
        )
        nodes.append(
            DiagramNode(
                key=key,
                label=label,
                kind=kind,
                path=f"{locator} :: {relative}"
                if relative
                else location.path or locator,
                uri=location.uri,
                service_type=location.service_type,
                entity_type=location.entity_type,
                **node_details(location, identity),
            )
        )
        return key

    def add_locations(
        artifact_key: str,
        sources: dict[str, Location],
        targets: dict[str, Location],
        inherited_from: str | None = None,
    ) -> None:
        for source in sources.values():
            source_key = add_location(source, "source")
            edges.append(DiagramEdge(source_key, artifact_key, "source"))
        for target in targets.values():
            target_key = add_location(target, "target")
            edges.append(
                DiagramEdge(artifact_key, target_key, "target", inherited_from)
            )

    def descend_catalog(
        current: Catalog,
        *,
        key: str,
        parent_key: str | None,
        inherited_targets: dict[str, Location],
        fallback: str,
        identity: str,
        target_owner: str | None,
        parent_path: str | None,
    ) -> None:
        directory = current.effective_path(parent_path)
        effective_targets = (
            current.targets if current.targets is not None else inherited_targets
        )
        owner = key if current.targets is not None else target_owner
        nodes.append(
            DiagramNode(
                key=key,
                label=_artifact_label(current, fallback),
                kind="catalog",
                path=directory,
                entity_type=current.entity_type,
                **node_details(current, identity, fallback if parent_key else None),
            )
        )
        if parent_key is not None:
            edges.append(DiagramEdge(parent_key, key, "contains"))
        add_locations(
            key,
            current.sources or {},
            effective_targets,
            owner if owner != key else None,
        )

        for name, resource in current.resources.items():
            resource_key = f"{key}/resource:{name}"
            nodes.append(
                DiagramNode(
                    key=resource_key,
                    label=_artifact_label(resource, name),
                    kind="resource",
                    path=resource.effective_path(directory),
                    entity_type=resource.entity_type,
                    **node_details(resource, identity + "/resource:" + name, name),
                )
            )
            edges.append(DiagramEdge(key, resource_key, "contains"))
            row = rows[id(resource)]
            for direction in ("pull", "push"):
                for route in counterparts(catalog, row, direction).values():
                    if direction == "pull":
                        location_key = add_location(
                            route.location, "source", route.relative
                        )
                        edges.append(DiagramEdge(location_key, resource_key, "source"))
                    else:
                        location_key = add_location(
                            route.location, "target", route.relative
                        )
                        edges.append(
                            DiagramEdge(
                                resource_key,
                                location_key,
                                "target",
                                owner if route.relative else None,
                            )
                        )

        for name, child in current.catalogs.items():
            child_key = f"{key}/catalog:{name}"
            if isinstance(child, CatalogLink):
                nodes.append(
                    DiagramNode(
                        key=child_key,
                        label=name,
                        kind="reference",
                        path=child.descriptor,
                        **node_details(child, identity + "/reference:" + name, name),
                    )
                )
                edges.append(DiagramEdge(key, child_key, "contains"))
                continue
            descend_catalog(
                child,
                key=child_key,
                parent_key=key,
                inherited_targets=effective_targets,
                fallback=name,
                identity=identity + "/catalog:" + name,
                target_owner=owner,
                parent_path=directory,
            )

    descend_catalog(
        catalog,
        key="catalog:root",
        parent_key=None,
        inherited_targets={},
        fallback="Catalog",
        identity="catalog:root",
        target_owner=None,
        parent_path=None,
    )
    return DescriptorGraph(tuple(nodes), tuple(edges))


def load_graph(path: Path | str) -> DescriptorGraph:
    """Load references, resolve provider metadata offline, and build a graph."""

    catalog = resolve(load(path, resolve_references=True))
    return build_graph(catalog)


def render_svg(graph: DescriptorGraph, output: Path | str) -> Path:
    """Render a compact left-to-right SVG with no optional runtime dependency."""

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(_svg(graph), encoding="utf-8")
    return output


def render_mermaid(graph: DescriptorGraph, output: Path | str) -> Path:
    """Write Mermaid flowchart source from the same resolved descriptor graph."""

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    # A bare root catalog is a container, not an artifact in the workflow.
    omitted = {
        node.key
        for node in graph.nodes
        if node.key == "catalog:root"
        and not node.path
        and not node.metadata.get("name")
        and not node.metadata.get("title")
        and not any(
            edge.kind != "contains"
            and (edge.source == node.key or edge.target == node.key)
            for edge in graph.edges
        )
    }
    nodes = [node for node in graph.nodes if node.key not in omitted]
    ids = {node.key: f"n{index}" for index, node in enumerate(nodes)}

    def label(node: DiagramNode) -> str:
        if node.kind in {"source", "target"} and node.path:
            if node.service_type is ServiceType.SHAREPOINT and "://" in node.path:
                parts = urlsplit(node.path).path.strip("/").split("/")
                site = parts[1] if len(parts) > 1 else "SharePoint"
                return f"SharePoint: {site}/{unquote(parts[-1])}"
            if node.service_type is ServiceType.GOOGLE_DRIVE and "://" in node.path:
                parts = urlsplit(node.path).path.strip("/").split("/")
                return f"Google Drive: {parts[-2] if len(parts) > 1 and parts[-1] == 'view' else parts[-1]}"
            if node.service_type is ServiceType.S3:
                return f"S3: {node.path.removeprefix('s3://')}"
            return f"{node.label}: {node.path}" if node.service_type else node.path
        return node.path or node.label

    lines = ["flowchart LR"]
    for node in nodes:
        lines.append(
            f"    {ids[node.key]}[{json.dumps(label(node), ensure_ascii=False)}]"
        )
    for edge in graph.edges:
        if edge.source in ids and edge.target in ids:
            lines.append(f"    {ids[edge.source]} --> {ids[edge.target]}")
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output


def _svg(graph: DescriptorGraph, *, interactive: bool = False) -> str:
    """Shared SVG markup for standalone and inline HTML output."""
    source_keys = {edge.source for edge in graph.edges if edge.kind == "source"}
    target_keys = {edge.target for edge in graph.edges if edge.kind == "target"}
    columns = (
        [node for node in graph.nodes if node.key in source_keys],
        [
            node
            for node in graph.nodes
            if node.key not in source_keys and node.key not in target_keys
        ],
        [node for node in graph.nodes if node.key in target_keys],
    )

    box_width = 260
    box_height = 74
    x_positions = (30, 350, 670)
    row_gap = 28
    max_rows = max((len(column) for column in columns), default=1)
    width = 960
    height = max(160, 40 + max_rows * (box_height + row_gap))
    positions: dict[str, tuple[int, int]] = {}

    for x, column in zip(x_positions, columns, strict=True):
        for index, node in enumerate(column):
            positions[node.key] = (x, 30 + index * (box_height + row_gap))

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        "<defs>",
        '<marker id="arrow" markerWidth="10" markerHeight="10" refX="8" refY="3" '
        'orient="auto" markerUnits="strokeWidth">',
        '<path d="M0,0 L0,6 L9,3 z" fill="#555"/>',
        "</marker>",
        "</defs>",
        '<rect width="100%" height="100%" fill="white"/>',
    ]

    for edge in graph.edges:
        if edge.source not in positions or edge.target not in positions:
            continue
        sx, sy = positions[edge.source]
        tx, ty = positions[edge.target]
        start_x = sx + box_width
        start_y = sy + box_height // 2
        end_x = tx
        end_y = ty + box_height // 2
        if edge.kind == "contains" and sx == tx:
            start_x = sx + box_width // 2
            start_y = sy + box_height
            end_x = tx + box_width // 2
            end_y = ty
        parts.append(
            f'<line x1="{start_x}" y1="{start_y}" x2="{end_x}" y2="{end_y}" '
            'stroke="#666" stroke-width="1.5" marker-end="url(#arrow)"/>'
        )

    for node in graph.nodes:
        x, y = positions[node.key]
        anchor = node.anchor or "node-" + sha256(node.key.encode()).hexdigest()[:20]
        interaction = ' tabindex="0" role="button"' if interactive else ""
        parts.append(
            f'<g id="{escape(anchor)}" class="diagram-node"{interaction} '
            f'aria-label="{escape(node.label)}">'
        )
        parts.append(
            f"<title>{escape(node.label)} — {escape(node.path or node.kind)}</title>"
        )
        parts.append(
            f'<rect x="{x}" y="{y}" width="{box_width}" height="{box_height}" '
            'rx="8" fill="#f8f9fa" stroke="#555"/>'
        )
        label = node.label if len(node.label) <= 30 else node.label[:27] + "..."
        parts.append(
            f'<text x="{x + 12}" y="{y + 25}" font-family="sans-serif" '
            f'font-size="14" font-weight="600">{escape(label)}</text>'
        )
        if node.path:
            path = node.path if len(node.path) <= 44 else f"{node.path[:41]}..."
            parts.append(
                f'<text x="{x + 12}" y="{y + 49}" font-family="monospace" '
                f'font-size="10">{escape(path)}</text>'
            )
        parts.append(
            f'<text x="{x + 12}" y="{y + 65}" font-family="sans-serif" '
            f'font-size="9">{escape(node.kind)}</text>'
        )

        parts.append("</g>")

    parts.append("</svg>")
    return "\n".join(parts) + "\n"


__all__ = [
    "DescriptorGraph",
    "DiagramEdge",
    "DiagramNode",
    "build_graph",
    "load_graph",
    "render_svg",
    "render_mermaid",
]
