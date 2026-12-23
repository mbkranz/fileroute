# AGENTS.md

Instructions in this file apply to the full repository.

## Goal

Fileroute describes local artifacts, their upstream sources and their downstream
targets. Use the CLI for catalog transfers and the public Python API for
composed operations. Providers own transport guarantees. Callers own approval,
durable recovery state and decisions about adopting existing content.

## Provider and metadata references

Consult the native [Microsoft Graph](https://learn.microsoft.com/graph/api/resources/onedrive)
and [Google Drive](https://developers.google.com/workspace/drive/api/reference/rest/v3)
APIs for provider behavior. Use [Data Package](https://datapackage.org/standard/)
and [OpenMetadata](https://github.com/open-metadata/OpenMetadataStandards)
as references for descriptor vocabulary.

## Preferred commands

Repository task orchestration lives in `pyproject.toml` under `[tool.poe.tasks]`.
Bootstrap Poe once with `uv tool install poethepoet==0.48.0`, then use the same
named tasks locally and in CI. Run `poe` with no task to list the available
commands.

- Install (CLI tool): `poe install`
- Sync project/dev dependencies: `poe sync`
- Sync explicit dev/test groups: `poe sync-dev`
- Run scripts: `uv run python <script-path>`
- Lint: `poe lint`
- Format: `poe format`
- Tests: `poe test`
- Lint and tests: `poe check`
- Release validation: `poe release-check`
- Safe local transfer plan: `poe dry-run pull <descriptor>` or `poe dry-run push <descriptor>`
- One-off Poe without installation: `uvx --from poethepoet==0.48.0 poe <task>`

## Release model

- Follow the [package release procedure](docs/contributing.md#package-releases)
  for branch versioning, preparation, publication, and artifact recovery. Use
  `poe release-check` for local pre-merge release validation and let the release
  workflow manage version changes.
- Save distributions before atomically pushing the release branch and tag. Never force-push release refs.
- On retries, identify the release by its source SHA and branch before calculating a new version; publish the saved artifact from the original run without rebuilding.
- Keep release helpers outside the installed package and retain `.github/workflows/publish-to-pypi.yaml` as the Trusted Publisher workflow filename.

## Architecture and refactoring

- Before an architectural review, design change, or refactor, load and apply the
  `python-clean-architecture` skill. Apply its general Python principles within
  this uv project and follow [Fileroute's architecture](docs/contributing.md#architecture)
  for the boundaries between the CLI, library, and provider clients.
- When a breaking refactor is explicitly requested, remove superseded paths,
  compatibility wrappers, and parallel implementations within the approved scope.
  Preserve required migration paths and document changes to public CLI and
  Python interfaces.
- If the skill is unavailable, state that limitation and follow these repository
  principles. Install or vendor the skill only on request.

## Engineering decisions

- Check whether each capability has a consumer. Prefer deletion, then consolidation.
  Start with the existing data owner or provider client. Use an ordinary function
  when no object owns the behavior. Validate authored and persisted contracts at
  their boundaries; use ordinary parameters or dataclasses for internal execution
  when no validated contract is needed.
- When adding or moving a provider operation, trace a real caller through the
  public API, including unchanged code. Document what the result proves about
  identity, location, version or bytes. Remove checks and downloads that repeat
  the same guarantee for the same pinned input. Keep fresh observations when a
  write or concurrent edit could invalidate the result.
- Identify the distinct regression each new test prevents. Reuse existing
  fixtures and parameterize related cases when they share the same setup.
- Test provider guarantees here. Keep caller tests for distinct policy or
  integration failures. Evaluate the net change across the provider, callers,
  tests and configuration, separating moved code from deleted behavior.
- Use one representation and execution path; output formats and CLI flags must
  project the same discovery, resolution and transfer logic. Resource properties
  describe the local artifact. A named collection scope applies only to registered members in
  that direction. Keep discovery separate. Verify provider hierarchy by identity.
  Empty catalogs never authorize a directory scan during ordinary transfer.
- Keep qualified resource names stable. Discovery updates observations and
  checks the full graph for existing bindings. Require explicit reassignment
  across collection boundaries. Validate every selected route before combining
  uploads. Protect every linked descriptor from pull outputs.
- Use URI, scoped path or stable identity consistently across both directions.
  Keep the authored binding across resolution and distinguish observations from
  verified outcomes and caller-owned decisions. Keep provider-specific guarantees
  with the provider; do not add a generic verification framework for symmetry.
  A provider response alone cannot establish byte equality.
- Preserve borrowed clients and sessions. Reconcile ambiguous writes at the exact
  destination. Never retry by replacing, renaming or switching to latest content.
  Keep credentials and signed URLs out of error details and logs.
- Preserve supported public entry points. Test behavior through them and document
  approved breaking changes and migration. Keep authentication explicit and
  synchronize configuration examples with the settings code.

## Documentation rule

- Document any non-obvious behavior in docstrings and `README.md`.
- Update generated CLI/API docs and use-case YAML/Mermaid blocks with: `poe docs-update`.
- Check generated docs and saved examples without changing files with: `poe docs-check`.
- Build documentation strictly with: `poe docs-build` (or update and build with `poe docs`).
- Validate generated docs and the strict build together with: `poe docs-validate`.
- Documentation tasks use `uv.lock` with `--frozen`; CI calls the same non-mutating tasks. See `docs/contributing.md`.
- For catalog or auth-profile schema changes, regenerate with `poe schema-update`
  and verify with `poe schema-check`. See [JSON Schemas and editors](docs/schemas.md).
- the __all__ variable is used to explicitly declare public API for each module. When adding new functions or classes that are intended to be part of the public API, make sure to include them in the __all__ list at the end of the module. This helps with clarity and maintainability of the codebase.
- Document design choices through doc strings. For example, the logic and source (like url and name of standard(s) or existing software like uv/git etc that provided either motivation of why property names were used)
