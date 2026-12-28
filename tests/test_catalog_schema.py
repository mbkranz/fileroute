"""Editor schema agrees with structural runtime validation."""

import importlib.util
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from fileroute.commands.config import resolve_descriptor_path, set_active_descriptor
from fileroute.descriptor import load, save
from fileroute.models import Catalog


@pytest.mark.parametrize(
    "value",
    [
        {"catalogs": {"surveys": {"path": "data", "resourcePathTemplate": "{id}.csv"}}},
        {"resources": {"guide": {"path": "guide.txt", "meta": {"custom": True}}}},
        {"catalogs": {"linked": {"descriptor": "child.yaml"}}},
        {
            "meta": {"custom key": [None, {"nested": [True, 2.5, "value"]}]},
            "sources": {
                "local-file": {"path": "input.qmd", "meta": {"path": "literal"}}
            },
            "targets": {},
            "catalogs": {
                "linked": {"descriptor": "child.yaml", "meta": {"owner": "team"}}
            },
        },
        {"pathTemplate": "{id}.csv"},
        {"basePath": "build", "catalogs": {"nested": {"basePath": "data"}}},
        {"path": "build", "basePath": "build"},
        {"$schema": "https://example.org/catalog.schema.json"},
    ],
)
def test_valid_schema(value):
    Catalog.model_validate(value)
    Draft202012Validator(Catalog.model_json_schema(by_alias=True)).validate(value)


@pytest.mark.parametrize(
    "value",
    [
        {"$schema": 42},
        {"name": "legacy"},
        {"resources": []},
        {"catalogs": {"bad": {"descriptor": "x.yaml", "path": "out"}}},
        {"catalogs": {"bad": {"name": "legacy"}}},
        {"basepath": "unintended"},
        {"catalogs": {"bad": {"descriptor": "x.yaml", "basePath": "out"}}},
        {"resources": {"bad": {"path": "file", "basePath": "out"}}},
        {"sources": {"bad": {"path": "input", "basePath": "out"}}},
        {"targets": {"bad": {"path": "output", "basePath": "out"}}},
        {"extra": "root"},
        {"catalogs": {"child": {"extra": "inline"}}},
        {"catalogs": {"child": {"descriptor": "child.yaml", "extra": "link"}}},
        {"resources": {"report": {"path": "report", "extra": "resource"}}},
        {"sources": {"local": {"path": "input", "extra": "source"}}},
        {"targets": {"remote": {"path": "output", "extra": "target"}}},
        {
            "sources": {
                "local": {"path": "input", "discovery": {"extra": "observation"}}
            }
        },
        {"meta": []},
        {"meta": None},
        {"sources": []},
        {"targets": []},
        {"sources": {"bad.name": {"path": "input"}}},
        {"sources": {"bad\n": {"path": "input"}}},
        {"targets": {"1st": {"path": "output"}}},
        {"resources": {"bad.key": {"path": "x"}}},
        {
            "resources": {
                "x": {
                    "path": "x",
                    "sources": {"source": {"path": "x", "descriptor": "y"}},
                }
            }
        },
        {"resourcePathTemplate": ""},
        {"resourcePathTemplate": "   "},
        {"resourcePathTemplate": 2},
    ],
)
def test_invalid_schema(value):
    with pytest.raises(ValueError):
        Catalog.model_validate(value)
    assert list(
        Draft202012Validator(Catalog.model_json_schema(by_alias=True)).iter_errors(
            value
        )
    )


def test_template_roundtrip(tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text('path: data\nresourcePathTemplate: "{id}.csv"\n')
    model = load(path)
    save(model, path)
    model = load(path)
    assert model.resource_path_template == "{id}.csv"
    assert model.model_dump(by_alias=True)["resourcePathTemplate"] == "{id}.csv"


def test_discovery_precedence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "resources").mkdir()
    legacy = Path("resources/descriptor.yaml")
    legacy.write_text("{}")
    assert resolve_descriptor_path() == legacy
    for suffix in ("json", "yml", "yaml"):
        path = Path(f"catalog.{suffix}")
        path.write_text("{}")
        assert resolve_descriptor_path() == path
    assert resolve_descriptor_path("explicit.yaml") == Path("explicit.yaml")
    set_active_descriptor(legacy)
    legacy.unlink()
    assert (
        resolve_descriptor_path() == legacy.resolve()
    )  # stale selection never falls back


def test_export_version_and_determinism(tmp_path):
    path = Path(__file__).parents[1] / "scripts/export_schema.py"
    spec = importlib.util.spec_from_file_location("export_schema", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    assert spec is not None
    assert spec.loader is not None
    spec.loader.exec_module(module)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="1.2.3"\n')
    destination = module.export(tmp_path)
    first = destination.read_bytes()
    assert module.export(tmp_path).read_bytes() == first
    schema = json.loads(first)
    assert "/v1.2.3/" in schema["$id"]
    Draft202012Validator.check_schema(schema)


def test_template_does_not_expand_transfers(tmp_path):
    from fileroute.transfer import plan_push

    (tmp_path / "out").mkdir()
    (tmp_path / "out/actual.csv").write_text("data")
    descriptor = tmp_path / "catalog.yaml"
    descriptor.write_text("""catalogs:
  output:
    path: out
    resourcePathTemplate: "{missing}.csv"
    targets:
      sharepoint:
        path: https://example.sharepoint.com/sites/dev/Shared%20Documents/output
""")
    with pytest.raises(ValueError, match="at least one local file"):
        plan_push(descriptor, root=tmp_path, selector="output")


@pytest.mark.parametrize(
    "existing",
    [
        {},
        {"fileroute-catalog.schema.json": "same"},
        {"fileroute-auth-profiles.schema.json": "same"},
        {
            "fileroute-catalog.schema.json": "same",
            "fileroute-auth-profiles.schema.json": "same",
        },
        {"fileroute-auth-profiles.schema.json": "different"},
        {
            "fileroute-catalog.schema.json": "same",
            "fileroute-auth-profiles.schema.json": "different",
        },
    ],
)
def test_release_schema_upload_is_idempotent(tmp_path, monkeypatch, existing):
    """Run the actual workflow shell with a local GitHub CLI stand-in."""
    import os
    import subprocess

    from ruamel.yaml import YAML

    workflow = YAML(typ="safe").load(
        (
            Path(__file__).parents[1] / ".github/workflows/publish-to-pypi.yaml"
        ).read_text()
    )
    command = workflow["jobs"]["release"]["steps"][-1]["run"]
    filenames = {"fileroute-catalog.schema.json", "fileroute-auth-profiles.schema.json"}
    directory = tmp_path / "dist/schemas"
    directory.mkdir(parents=True)
    for filename in filenames:
        (directory / filename).write_text("same")
    executable = tmp_path / "gh"
    executable.write_text("""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
args = sys.argv[1:]
existing = json.loads(os.environ["EXISTING"])
if args[1] == "view" and "--json" in args:
    print("\\n".join(existing))
elif args[1] == "download":
    filename = args[args.index("--pattern") + 1]
    (Path("existing") / filename).write_text(existing[filename])
elif args[1] == "upload":
    with Path("events").open("a") as handle:
        handle.write(Path(args[3]).name + "\\n")
""")
    executable.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "TAG": "v1.2.3",
            "EXISTING": json.dumps(existing),
        },
        capture_output=True,
    )
    mismatch = "different" in existing.values()
    assert (result.returncode == 0) == (not mismatch)
    events = tmp_path / "events"
    uploaded = set(events.read_text().splitlines()) if events.exists() else set()
    assert uploaded == (set() if mismatch else filenames - existing.keys())


@pytest.mark.parametrize(
    "missing", ["fileroute-catalog.schema.json", "fileroute-auth-profiles.schema.json"]
)
def test_release_rejects_incomplete_schema_bundle_before_remote_changes(
    tmp_path, missing
):
    import os
    import subprocess

    from ruamel.yaml import YAML

    workflow = YAML(typ="safe").load(
        (
            Path(__file__).parents[1] / ".github/workflows/publish-to-pypi.yaml"
        ).read_text()
    )
    command = workflow["jobs"]["release"]["steps"][-1]["run"]
    directory = tmp_path / "dist/schemas"
    directory.mkdir(parents=True)
    for filename in {
        "fileroute-catalog.schema.json",
        "fileroute-auth-profiles.schema.json",
    } - {missing}:
        (directory / filename).write_text("schema")
    executable = tmp_path / "gh"
    executable.write_text("#!/bin/sh\necho remote-change >> events\n")
    executable.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "TAG": "v1.2.3",
        },
        capture_output=True,
    )
    assert result.returncode != 0
    assert not (tmp_path / "events").exists()
