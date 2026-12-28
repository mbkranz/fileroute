"""Read-only inspection of SharePoint schema metadata."""

from pathlib import Path

import typer

from fileroute.commands.auth import metadata_client
from fileroute.commands.toolkit import echo_json

sharepoint_app = typer.Typer(help="Inspect SharePoint lists and document libraries.")


@sharepoint_app.command("columns")
def columns(
    url: str = typer.Argument(help="Canonical list, library or folder URL."),
    titles: list[str] | None = typer.Argument(
        None, help="Exact display titles. Omit to show all columns."
    ),
    profile: str | None = typer.Option(
        None, "--profile", help="Use a saved SharePoint profile."
    ),
    config: Path | None = typer.Option(
        None, "--config", help="Profile configuration file."
    ),
) -> None:
    """Print list identity and column definitions as JSON without reading items or file contents."""
    from fileroute.clients.sharepoint import SharePointClient, SharePointList

    with metadata_client(url, profile, config, sharepoint_only=True) as (
        client,
        source,
    ):
        assert isinstance(client, SharePointClient)
        if not isinstance(source, SharePointList):
            if source.entity_type != "Directory":
                raise typer.BadParameter("Use a list, document library or folder URL.")
            source = SharePointList(
                source.context["site_id"],
                client.library_list_id(source.context["drive_id"]),
            )
        definitions = (
            client.list_columns(source, titles).values()
            if titles
            else client.column_definitions(source)
        )
        echo_json({
            "siteId": source.site_id,
            "listId": source.list_id,
            "columns": list(definitions),
        })


__all__ = ["sharepoint_app"]
