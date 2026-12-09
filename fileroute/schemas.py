"""Editor schema associations; runtime validation never fetches these URLs."""

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import re
from typing import Literal


def schema_url(document: Literal["catalog", "auth-profiles"]) -> str:
    """Identify a stable release schema, or a local schema for unreleased work.

    GitHub Release assets mirror the generated ``schemas/`` definitions. Pin
    stable installations for reproducible editor validation. Source checkouts
    use local definitions, which can differ from the last immutable release;
    other unpublished installs use latest stable.
    """
    filename = f"fileroute-{document}.schema.json"
    root = Path(__file__).resolve().parents[1]
    local = root / "schemas" / filename
    if local.is_file() and (root / "pyproject.toml").is_file():
        return local.as_uri()
    try:
        installed_version = version("fileroute")
    except PackageNotFoundError:
        installed_version = ""
    if re.fullmatch(r"\d+\.\d+\.\d+", installed_version):
        release = f"download/v{installed_version}"
    else:
        release = "latest/download"
    return f"https://github.com/mbkranz/fileroute/releases/{release}/{filename}"


__all__ = ["schema_url"]
