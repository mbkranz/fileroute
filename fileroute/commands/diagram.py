from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Optional
from enum import StrEnum

import typer

from fileroute.commands.toolkit import DESCRIPTOR_DEFAULT_HELP, prepare_descriptor_path


class Detail(StrEnum):
    summary = "summary"
    full = "full"


def register_diagram_command(app: typer.Typer) -> None:
    @app.command(
        "diagram",
        help="Render descriptor sources, artifacts, and targets as SVG, HTML, Markdown, or Mermaid.",
    )
    def diagram_command(
        descriptor: Optional[Path] = typer.Argument(None, help=DESCRIPTOR_DEFAULT_HELP),
        output: Path = typer.Option(
            Path("fileroute-diagram.svg"),
            "--output",
            "-o",
            help="Output .svg, .html, .md, or .mmd file (Markdown also writes a companion SVG).",
        ),
        detail: Detail = typer.Option(
            Detail.summary,
            help="Metadata exported in HTML/Markdown; SVG remains compact.",
        ),
    ) -> None:
        """Render the resolved descriptor workflow without authenticating."""

        from fileroute.diagram import load_graph, render_mermaid, render_svg
        from fileroute.diagram_reports import render_html, render_markdown

        try:
            match output.suffix.lower():
                case ".svg":
                    renderer = render_svg
                case ".mmd":
                    renderer = render_mermaid
                case ".html" | ".htm":
                    renderer = partial(render_html, detail=detail.value)
                case ".md" | ".markdown":
                    renderer = partial(render_markdown, detail=detail.value)
                case _:
                    raise ValueError(
                        "Output must end in .svg, .html, .htm, .md, .markdown, or .mmd."
                    )
            graph = load_graph(prepare_descriptor_path(descriptor))
            destination = renderer(graph, output)
        except (OSError, ValueError) as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        typer.echo(f"Rendered descriptor diagram: {destination}")
