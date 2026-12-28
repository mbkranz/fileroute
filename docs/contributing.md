# Contributing and releases

Run the checks from a repository checkout:

```bash
uv tool install poethepoet==0.48.0
poe check
poe docs-validate
```

`poe check` runs Ruff, ty and pytest. Use `poe typecheck` for the package, scripts, examples and tests alone.

`poe docs-update` refreshes the generated CLI/API reference and the YAML
and Mermaid blocks on the [use-cases page](use-cases.md). Commit generated
changes with their source changes; `poe docs-check` detects stale output.
`poe docs-build` runs a strict MkDocs build; `poe docs-serve` previews it.
One-off task usage is `uvx --from poethepoet==0.48.0 poe <task>`.
Provider tests use mocks and do not establish live tenant access.

`poe schema-update` regenerates catalog and authentication-profile JSON Schemas
in `schemas/`; commit both generated files with their model changes.
`poe schema-check` compares the complete bundle without writing and runs in
`poe release-check`. Field descriptions, examples, and provider/mode rules come
from the models. See [JSON Schemas and editors](schemas.md).

Documentation tasks use `uv.lock` with `--frozen`. Use `poe docs` to
regenerate and build locally, or `poe docs-validate` to check generated files
and build strictly without regenerating sources. Both PR and release CI call
`poe release-check`, which includes this validation; Pages deployment calls
`poe docs-validate` separately. CI never regenerates or auto-commits docs.

Field names draw on [Data Resource](https://datapackage.org/standard/data-resource/),
[DCAT](https://www.w3.org/TR/vocab-dcat-3/), and
[OpenMetadata Drive Service](https://docs.open-metadata.org/latest/main-concepts/metadata-standard/schemas/entity/services/driveservice).

## Descriptor migrations

The keyed format is a breaking change. Use `fileroute migrate INPUT OUTPUT_DIR`
for the preceding named-list format and `$ref` links; see the
[descriptor migration guide](descriptors.md#migrate-the-old-format).
The normal loader has one canonical representation. Legacy interpretation stays
in the migration module. For ambiguous nested paths, specify the original path convention with
`--input-paths`. Compare effective paths and transfer plans before adoption.

## Package releases

`poe release-check` validates code, generated schemas/docs, and the strict site build; `poe build` creates
a local wheel and source distribution. Normal releases should not edit the
version manually. The `publish-to-pypi.yaml` workflow handles three jobs:
prepare, publish, and (on `main`) GitHub Release.

Pushes to `dev` begin or increment a patch prerelease
(`1.0.0 → 1.0.1.dev1 → 1.0.1.dev2`). Pushes to `main` promote a
prerelease or advance a stable patch. After a stable release, merge updated
`main` into `dev` as needed to align version baselines.

`poe release --branch dev --source <full-commit-sha>` prepares a release in
a clean checkout: it uses `uv version --no-sync`, builds distributions,
regenerates the two versioned JSON Schemas, commits the version and source
schemas, and creates an annotated tag locally. CI saves the
distributions before atomically pushing the commit and tag. The workflow
shares one release concurrency group across branches; a stale push fails
instead of overwriting newer work. Its `GITHUB_TOKEN` push does not
recursively trigger another push workflow.

PyPI uses Trusted Publishing bound to this repository and the exact
`publish-to-pypi.yaml` workflow filename. Stable `main` versions receive
a GitHub Release after PyPI succeeds. Branch rules must permit the version
commit. README-only changes publish the documentation site, not a new
package; PyPI displays the updated README at the next package release.

Both schemas are saved under `dist/schemas/` with the build artifact and
attached to stable GitHub Releases after publication. Release preparation and
publishing reject incomplete bundles. Retries compare every existing schema
asset with its saved bytes before uploading missing assets, and never replace
an asset with different contents. The release identity permits only version
files and the two expected source-schema paths.

For a failed publish, rerun failed jobs on the **original Actions run**;
the job reuses its saved distributions. A full rerun locates the unexpired
artifact from the original source commit. An existing GitHub Release is
left intact. If the artifact expired or was deleted after the version push,
stop and recover the exact files; never rebuild an already published
version. If preparation failed before the atomic push, a new attempt may
rebuild the still-unpublished artifact.

`poe release-test` tests the helper with temporary local Git remotes and
real uv version changes; builds are mocked. No test publishes a package or
contacts cloud providers.

## Architecture

`models.py` owns the descriptor models and provider enum;
`descriptor.py` handles local I/O, traversal, references and named collection
membership. `resolution.py` interprets the selected locator.
`discovery.py` scans metadata and reconciles registrations. `diagram.py` and `diagram_reports.py` project that metadata
into a provider-neutral graph and SVG/HTML/Markdown outputs. `transfer.py`
plans and executes pull/push; `migration.py` performs explicit legacy
conversion. `item.py` models live provider-backed hierarchies, while
`clients/` and `auth/` own provider API and credentials and `commands/`
owns CLI interaction. Descriptor traversal is separate from live remote
traversal: diagramming does not authenticate or transfer data.

`conversion.py` co-locates typed request/result/profile models with explicit
DOCX/Markdown functions and adapts Pandoc's native document model.
Transfer operations call those functions for the inferred DOCX source/target and
Markdown local path; CLI pull/push use the same plans and receipts as Python.
`clients/googledrive.py` owns exact Drive observations, reserved-ID creation and
conditional moves. `acquisition.py` owns local byte verification and reuse of
caller-verified content. Project workflows own custom processing and publication decisions. Metadata
models and provider clients contain no conversion implementation. Keep meaningful validation and file-safety
checks beside the operations; introduce dispatch only for demonstrated authored
configuration requirements. See the [function-first scope plan](plans/function-first-processing.md)
for the decision and implementation boundaries. Poe remains a separately
installed development task runner.

Runtime items expose `refresh()`, `children`, `get_path()`,
`iter_items()`, `iter_files()`, and `download()`.
`item.to_catalog()` emits local artifact paths and remote provenance.
Runtime paths are relative to the provider container; `get_path()` is
relative to the current item. Recursive traversal uses a snapshot until
refresh or mutation invalidates it.

## Roadmap

Live development-tenant validation is still needed for canonical descriptors;
mocked tests cannot prove access or real transfers. Future capabilities should
follow demand: SharePoint upload sessions for files
above 250 MB, and a small Rich terminal diagram view. Keep transformation tools
such as Quarto in explicit application-owned functions. Revisit descriptor-driven
processing only when repeated real workflows justify a shared execution contract;
provider clients continue to transfer bytes.

After the first documentation deployment, evaluate Zensical in a separate PR
against the same pages, diagrams, and strict build checks before changing the
site generator.
