# fileroute

Fileroute records where project artifacts come from, where they live locally,
and where they should be published. A YAML or JSON descriptor connects local
files to SharePoint, Google Drive, and S3 locations. Preview transfers without
credentials, visualize the relationships, pull remote inputs, and publish to
supported targets through the CLI or Python API. Python 3.11+ is required.

**Transfer support.** Pull from SharePoint, Google Drive, and S3. Push to
SharePoint, Google Drive, and [explicit S3 object keys](docs/transfers.md#s3-publication).
Pull and push infer the built-in DOCX/Markdown review conversion from source, local path, and target formats. Other processing stays in ordinary application functions.

For Python downloads, use `item.download(target=path)` across providers. This replaces the SharePoint and S3 keyword `target_dir`. If a source changes or disappears during a pull with metadata writeback, check `receipt.metadata_error` before retrying. The completed file remains on disk.

## Check access without a catalog

```bash
uv run fileroute auth check --url 'https://drive.google.com/drive/folders/FOLDER_ID'
uv run fileroute sharepoint columns 'https://contoso.sharepoint.com/sites/data/Lists/Requests' Title Stage
```

Both commands read metadata with [provider defaults](docs/authentication.md#check-a-url)
or an explicit `--profile NAME`. They never transfer file contents or test writes.
For a library or folder URL, `sharepoint columns` shows the library schema.
Omit titles to inspect all columns returned by Graph. Requested display titles
must match exactly and uniquely.

## Create forms from a local schema

Run `python -m examples.forms.generate` for a credential-free preview of
[the example](examples/forms/catalog.yaml). A local `jsonschema` resource has
explicit `Form` targets. Use `plan_forms` to preview all targets. File push and
online descriptor resolution reject forms. Only an explicit provider call writes.

```python
from fileroute.descriptor import load
from fileroute.forms import form_source

schema, targets = form_source(load(root / "catalog.yaml"), "reservations", root=root)
google_id = google.create(drive, schema, targets["google"], record=save_google_id)
list_id = sharepoint.create(rest, schema, targets["sharepoint"], record=save_list_id)
```

The two calls are independent. See [provider inputs](examples/forms/generate.py)
and [the synthetic Playwright example](examples/forms/check_playwright.py).
Both clients build their own plan. They never execute a caller-edited HTTP batch.
The schema supports closed string variants selected by a required discriminator.
The application owns eligible choices, authorization and answer validation.

- `GoogleForms` borrows an authenticated `GoogleDriveClient`. Use an account with
  Forms write and Drive placement rights. No scope is added automatically.
  Supply one of `driveId`, `rootId` or a unique `drive` with a relative path.
  The filename is the Drive document title. The schema title faces respondents.
  [Forms create](https://developers.google.com/workspace/forms/api/reference/rest/v1/forms/create)
  allocates an unpublished draft. Drive places it in the resolved existing parent.
  A revision-controlled Forms batch adds verified email collection and questions.
  Readback checks the unlinked draft, settings, routing and IDs. Bind the ID before calling
  `publish(client, schema, target)`. This opens responses and leaves sharing to
  the owner. Check with `verify(..., published=True)`. Call `responses(...)` for
  all pages of a small form or pass `response_id` for one submission. Both paths
  check the layout and revision before returning sensitive answers. Keep the
  plan's question map and the time verified collection began.
- `SharePointForms` uses Fileroute's `SharePointRest(page, target)` from an existing
  signed-in Playwright session. The caller retains the browser. The transport owns
  same-origin requests, digests and ETags. The list URL, signed-in site and lookup
  library must match. The client creates a generic list, reuses Title, adds input
  fields, then sets the default item content type layout. It checks field metadata,
  choices, lookup, visible links, required flags and layout. Conditional
  guidance does not enforce validation. Workflow columns are a separate concern.

For interactive setup, install the optional Python package `playwright>=1.51,<2`
and the selected browser. A caller can also borrow a signed-in page directly.
Provide the site explicitly for name-only Graph lookups via `SHAREPOINT_HOST_URL`
or the client’s `host_url`. Canonical list URLs supply their own host.

```python
from fileroute.clients.sharepointrest import SharePointRest, SharePointTarget, sign_in

target = SharePointTarget.from_urls(targets["sharepoint"].uri, lookup_library_url)
with sign_in(target, "chromium", wait_for_user=lambda: input("Finish sign-in, then press Enter")) as page:
    rest = SharePointRest(page, target)
    session = sharepoint.setup(rest, schema)
    changes = session.plan()  # existing list, read-only
    # After review, session.apply(changes) checks the plan again before writing.
```

When `changes.unversioned` lists fields or the item layout, automatic creation
and ordinary `apply` stop before editing them. A caller can show the plan, warn
that concurrent changes may be overwritten and, only with explicit approval,
call `session.apply(changes, allow_unversioned=True)`. Pause other form edits.
The session compares the preview again and rereads each affected setting
before writing. It sends any available tag, verifies the fields and layout
and stops on a mismatch. A read followed by a write is not atomic. A rejected
conditional write is never retried without its tag. This option does not affect
deletion, list items, documents or library settings.

Serialize creation per destination. Before each new attempt persist a pending
record. The required `record(id)` callback must durably save the allocated ID
before configuration. Preserve the scope and path with `serviceId` and
`locateBy: serviceId` for Google. Keep the list URI with `serviceId` and
`locateBy: uri` for SharePoint. Call `provider.verify(client, schema, target)` for read-only checks on bound forms. An existing
unbound name is a conflict. A partial creation is never automatically replaced.
After interruption, reconcile the exact ID, including `FormCreationUnconfirmed.service_id`
when available. If no ID was returned, inspect the provider before any new
attempt. Errors from the borrowed REST adapter can propagate. A missing file at
the final path cannot rule out an unplaced draft. Neither a name check nor two
provider calls give an atomic transaction.

## Worksheet ranges and records

Use a bound worksheet for live data. File downloads and exports still use
the ordinary Drive or SharePoint APIs. With configured clients and IDs:

```python
from fileroute.conversion import records_to_table, table_to_records
from fileroute.tabular import TabularReader, select, table_from_grid, where_eq


def pending(sheet: TabularReader):
    table = table_from_grid(sheet.read_range("A1:D200"))
    return select(where_eq(table, "Status", "Pending"), ("ID", "Owner"))


google = drive.sheets.worksheet(spreadsheet_id, sheet_id=0)
excel = sp.excel.worksheet(drive_id, item_id, worksheet_id)
rows = table_to_records(pending(google))
report = records_to_table(rows, columns=("ID", "Owner"))
excel_rows = pending(excel)
```

Use the worksheet while its parent client is open. Enable Google Sheets v4
and grant access to the spreadsheet. Numeric tab IDs survive renames.
Excel range reads and writes require delegated Graph `Files.ReadWrite`.
App-only authentication still works for supported SharePoint operations.
A raw token's permissions are checked by Graph.

Each bounded read returns tuple rows padded to the requested dimensions.
The default limit is 100,000 cells per request, configurable with
`worksheet(..., max_cells=...)`. Use unique text headers. Local selection,
filtering and slicing retain empty rows unless explicitly excluded.
For SharePoint records project scalar fields first. Keep item IDs and ETags
with the observation used for conditional updates.

To update one cell use `excel.write_range("C4", (("Approved",),))`.
Supply the exact rectangular shape. None skips a cell. Both providers
reject empty strings and all-skipped writes. Sheets writes RAW literals.
Excel rejects formula prefixes and may interpret numbers or dates according
to cell formatting. Updates target coordinates and can overwrite formulas.
Never infer a row identity from a filtered result. If a write raises
`fileroute.exceptions.WorksheetWriteUnconfirmed`, inspect the destination
before deciding whether to retry. See the [worksheet design](docs/plans/fileroute-sheets-review.md)
and the [optional SQL idea](docs/ideas/fileroute-sql-idea.md).

## Catalogs and resources

Both `plan_pull()` and `plan_push()` accept a path or a Python `Catalog`.
Use `load(path, resolve_references=True)` to expand links and retain the
descriptor origins required for `pull(..., write=True)`. A catalog built
entirely in memory can download files and return receipts without writeback.

If two catalogs share a Python resource object, select its qualified name to
use the intended parent directory and destination.

A catalog groups registered files and can declare shared source and target
folders. Each resource has a local file path relative to its catalog. The
qualified key identifies the resource, even when its remote file is renamed.
Use a local `descriptor` link to maintain part of the catalog in another file.

For either direction, omit the mapping or use null to inherit. Set
`sources: {}` to skip retrieval or `targets: {}` to skip publication.
An explicit mapping replaces the inherited one within the enclosing named
folders. Put custom metadata in `meta`. See the
[worked example](docs/use-cases.md#transfer-only-registered-files).

Ordinary transfers use registered files. To copy a directory tree, explicitly
select a childless catalog with a path and its own folder route and pass
`--recursive`. Preview with `--dry-run`. For a template, run
[`discover`](docs/transfers.md#discover-and-pull) to register matching files first.

Run `fileroute migrate OLD_DESCRIPTOR NEW_DIRECTORY --dry-run` to check an
older descriptor and its links, then run it without `--dry-run` to write the
converted files. The migration handles location lists, custom metadata, and
older source locators. See the [migration guide](docs/descriptors.md#migrate-the-old-format).

## Get started

This page describes the code in this checkout. Run `uv run --frozen fileroute --help`
here to try the [unreleased changes](docs/release-notes.md#unreleased).
The package index may have an earlier version.

Push stages each payload before the first upload.
Use `--run-dir` to keep those exact bytes and their SHA-256 receipts.

For a repeatable project workflow, add Fileroute as a dependency and commit the
descriptor and `uv.lock`:

```bash
uv add fileroute
uv run fileroute diagram config/fileroute.yaml
uv run fileroute pull config/fileroute.yaml --dry-run
```

For occasional CLI use, run the published tool in a separate environment:

```bash
uvx fileroute diagram config/fileroute.yaml
uvx fileroute pull config/fileroute.yaml --dry-run
```

`uv run` uses the project's dependencies and supports Python imports;
`uvx` does not install Fileroute into the project. Pin a version with
`uv add 'fileroute==X.Y.Z'` or
`uvx --from 'fileroute==X.Y.Z' fileroute --help`.
See uv's [project](https://docs.astral.sh/uv/concepts/projects/run/),
[dependency](https://docs.astral.sh/uv/concepts/projects/dependencies/), and
[tool](https://docs.astral.sh/uv/concepts/tools/) guides.

One supported workflow downloads a selected SharePoint file to a local artifact
and publishes it to two SharePoint destinations:

```yaml
resources:
  monthly-report:
    path: artifacts/monthly-report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/monthly-report.csv
    targets:
      published_copy:
        uri: https://contoso.sharepoint.com/sites/reports/Shared%20Documents/monthly-report.csv
      retention_copy:
        uri: https://contoso.sharepoint.com/sites/archive/Shared%20Documents/monthly-report.csv
  annual-report:
    path: artifacts/annual-report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/annual-report.csv
    targets:
      published_copy:
        uri: https://contoso.sharepoint.com/sites/reports/Shared%20Documents/annual-report.csv
```

`published_copy` and `retention_copy` name two different destinations on SharePoint.

Save this as `config/fileroute.yaml`, replace the example URLs, and run:

```bash
uv run fileroute resolve config/fileroute.yaml
uv run fileroute diagram config/fileroute.yaml
uv run fileroute list config/fileroute.yaml
uv run fileroute pull config/fileroute.yaml --select monthly-report --dry-run
uv run fileroute pull config/fileroute.yaml --select monthly-report
uv run fileroute push config/fileroute.yaml --select monthly-report --dry-run
uv run fileroute push config/fileroute.yaml --select monthly-report
```

Omit `--select` to process all eligible resources; selecting a catalog includes
its descendants. A selected pull uses its remote source, while a selected push
publishes to all effective targets.

`resolve` parses locators offline; `resolve --online --write` verifies remote
locations and refreshes source metadata while preserving the selected locator.
SharePoint path-bearing Office links such as `/:w:/r/sites/...` are parsed like
direct `/sites/...` URLs, preserving the original link and excluding its query
string and fragment from the remote path. Opaque sharing links such as
`/:w:/s/...` are not supported by the offline parser.
Plain `pull` reports the location it read. Add `--write` to save observations
for explicit sources. `diagram` and
dry runs also work without provider access; `--online` and actual transfers
require credentials. Configure a reusable authentication profile, then select it
for a transfer or set `authProfile` on individual source/target locations:

```bash
uv run fileroute auth configure work --provider sharepoint --mode delegated
uv run fileroute auth login sharepoint --profile work
uv run fileroute pull config/fileroute.yaml --profile work
```

Configuration prompts for the Entra app and SharePoint settings. The app must
allow interactive public-client sign-in and have the permissions needed for the
intended sites. Later commands reuse the MSAL session silently when possible.
Run `uv run fileroute auth logout --profile work` to clear the cached session
and keep the profile settings.

Existing environment and `.env` workflows remain supported. For delegated
SharePoint sign-in across CLI invocations, copy the app and site settings into
a named profile. See the [authentication guide](docs/authentication.md) and
[profile template](examples/auth/profiles.yaml).

Python callers explicitly load a private `.env` file with
`dotenv.load_dotenv(path, override=False)` before building named-profile clients;
profile secret references read the process environment. Use provider clients in
a `with` block, or call `close()`, to release sessions they create. Injected
sessions remain caller-owned. Transfers, online resolution, and profile checks
close their internally created HTTP clients automatically. Microsoft clients
ask MSAL for a usable token before each authenticated request; runtime renewal
never opens a browser. See [Python client lifecycle](docs/authentication.md#python-client-lifecycle).

To publish a new file to Google Drive, target an existing folder; Fileroute
creates or replaces the file below it. An exact file URL instead replaces that
file by ID and preserves its existing name:

```yaml
resources:
  report:
    path: artifacts/report.csv
    targets:
      team_folder:
        uri: https://drive.google.com/drive/folders/FOLDER_ID
      existing_report:
        uri: https://drive.google.com/file/d/EXISTING_FILE_ID/view
```

These targets request two copies. If both resolve to the same file,
Fileroute checks both routes before combining equivalent uploads. See [Transfers](docs/transfers.md)
for nested folders, shared drives, and ambiguous names.

## Documentation

Use `fileroute discover` to find remote files and build a catalog when you know
the remote folder or prefix and a path pattern. It does not download file
contents. Use `fileroute pull` to download files to the local paths in a catalog
you wrote or discovered.
See [discovery and pull](docs/transfers.md#discover-and-pull) and the
[discovery walkthrough](docs/use-cases.md#discover-files-and-pull-a-concrete-catalog).

For a source or target, use a scoped `path`, a `uri`, or a provider
`serviceId`. If you record more than one, `locateBy` selects the authoritative
locator. `locateBy: serviceId` follows the item. `locateBy: path` follows the item
currently at the declared path. Lookup uses only the selected locator.
See [source locators](docs/descriptors.md#source-locators).

- [Descriptor model, paths, references, and resolution](docs/descriptors.md)
- [More use cases, saved YAML, and generated diagrams](docs/use-cases.md)
- [Transfer behavior and provider support](docs/transfers.md)
- [Diagram formats and Python graph API](docs/diagram.md)
- [JSON Schemas and editor completion](docs/schemas.md)
- [CLI reference](docs/cli.md) and [Python API](docs/api.md)
- [Agent Skill for coding agents](.agents/skills/fileroute/SKILL.md)
- [Development, migration, and package releases](docs/contributing.md)

The descriptor `path` is a local artifact for transfers. `sources` are
upstream inputs or provenance; `targets` are publication destinations.
For nested edits, `fileroute list` shows exact JSONPath selectors; the leading
`$` is optional when passing one to `list`, `update`, or `add --parent`.
Diagrams show intent, not a completed transfer. Use `fileroute --help` for
commands and options. To develop this repository, run `uv sync` and see the
[contributor guide](docs/contributing.md).

### HTTP retries and upload recovery

Fileroute retries transient Microsoft Graph reads and content PUTs up to three times,
respecting `Retry-After` when supplied. A content PUT reopens the local file on
each attempt. Folder-creation POSTs are not automatically replayed after an
uncertain result. Google Drive resumable uploads query the upload session after
a transient or rate-limit error and continue from the byte offset confirmed by
the server. Network and HTTP failures retain their provider-specific exception
types and expose `status_code`, `response_text`, `response_json`, and
`response_headers` for callers that need details.

## Transfer outcomes

`pull --write` records observed source metadata and a UTC `lastPullDateTime`
in the physical descriptor after successful acquisition. Inherited resource
sources require plain pull. Inspect receipts for completed downloads and
metadata save errors. A pull cannot overwrite the catalog or a linked descriptor
with downloaded content. [Pull writeback](docs/transfers.md#pull)

Publication checks folder boundaries before combining equivalent destinations
and rejects conflicting profiles. Use the [verified handoff operations](docs/transfers.md#verified-sharepoint-handoffs)
when archives require exact bytes or a historical version.

For editable SharePoint drafts, `item, created = client.create_file_if_absent(drive_id, folder_id, name, content)` checks the destination and item identity without downloading the file. Verify ownership before reusing an item when `created` is false. The application can compare document fields. For archives, pass `verify_content=True` to require exact SHA-256 readback.

For document library metadata, call
`names = client.resolve_column_names(drive_id, ["Project.Code", "Review status"])`.
Use `names["Project.Code"]` as the Graph field key for reads and writes.
The client reads the library's visible columns on each call, follows pagination
and matches display titles exactly, including case. A missing or ambiguous
title raises `GraphApiDriveError`. Resolve once per operation and reuse the
mapping for verification. No columns are created or renamed.

For a canonical `/sites/<site>/Lists/<name>` URL, use
`SharePointClient.parse_list_url(url)` offline or `client.resolve_list(url)` to
check the configured tenant and retrieve the Graph identity. Pass the returned
list to `column_definitions` for all columns, or `list_columns` for exact titles.
Use the same list with `list_item_ids` and `get_list_item`. Resolve document lookups with
`library_list_id` and `lookup_drive_item`. For library fields use the drive ID
and drive item ID together. Use the list item ETag for `update_fields_if_match`
and the drive item ETag for `move_if_match`. Both methods send one conditional
write. Read back the exact item after success or a lost response before retrying.

Use `file_in_folder` to inspect an exact filename under a known parent.
`get_file_metadata(drive_id, item_id)` checks file and drive identity, excludes
remote items and folders, and returns the current parent, ETag and web URL.
Callers check the expected folder and file type for their workflow.
`latest_version` returns version metadata alone. `download_current_version`
also returns the current bytes. Pass `expected=get_file_metadata(...)` to
check that the item and ETag stay stable across the read. `download_version`
reads a pinned version. On a history 404 it accepts current bytes only for
the same version ID and a stable file. Permission failures propagate.

## Root catalogs and profile schemas

Use `catalog.yaml` (also `.yml` or `.json`) as a project resource inventory.
Discovery checks an explicit argument, then the activated descriptor, then a root
catalog, then `resources/descriptor.*`. A stale activation remains an error;
Fileroute does not search parent directories.

Each catalog and resource `path` is relative to its containing catalog. The root
catalog starts at the transfer working root. A catalog with `path: build`, its
child with `path: surveys`, and a resource with `path: schema.json` resolve to
`build/surveys/schema.json`. A linked catalog inherits the same directory as an
inline child. Use `fileroute migrate OLD_DESCRIPTOR NEW_DIRECTORY --dry-run` to
preview conversion of working-root-relative paths from 0.3.0 and earlier.
For ambiguous nested paths specify `--input-paths working-root` for those
legacy files or `--input-paths parent-relative` for current files.
Catalogs also accept `basePath` as an input alias for `path`. If both appear,
their values must agree. Saving a descriptor writes the canonical `path` field.

`Catalog.resourcePathTemplate` matches paths relative to the composed directory of the declaring catalog.
`pathTemplate` is also accepted as an input alias. During `resolve`, Fileroute
uses the [`parse`](https://pypi.org/project/parse/) library to extract named
fields into each resource's `pathProperties` (`resource.path_properties` in
Python):

```yaml
profile: fileroute-catalog
targets: {}
catalogs:
  surveys:
    path: data
    resourcePathTemplate: "{surveyid}/{env}/v{version}/schema.json"
```

Absolute paths and URI templates match the whole resource path. For example:

```yaml
pathTemplate: "drive://test/{var1}/{var2}/file1.csv"
resources:
  file1:
    path: "drive://test/xx/yy/file1.csv"
```

`fileroute resolve catalog.yaml` returns `pathProperties: {var1: xx, var2: yy}`
for `file1`. The entire path, including a literal filename, must match. Use `{filename}` to extract varying filenames. Matching is
case-sensitive, normalizes path separators, and supports `parse` format types
such as `{year:d}`. Named fields supply metadata; anonymous fields do not.

The nearest catalog template applies to its resources and descendants. Relative
templates use the declaring catalog's `path`; child templates replace inherited
ones. Resolution replaces computed properties, clearing them to `{}` for a
nonmatching path, so old folder metadata cannot survive a path change. Without
an applicable template, authored `pathProperties` are preserved. Loading alone
does not calculate properties; use `resolve` or `fileroute resolve --write` to
calculate or persist them. Saves use the canonical `resourcePathTemplate` name;
conflicting values for its two input names are rejected.

Transfers use explicit resource paths. A DOCX `sources` location with a Markdown
resource `path` makes `pull` import a review document automatically. A DOCX
`targets` location makes `push` restore it as DOCX. No separate conversion command
or processing declaration is needed. Opaque URLs and folder targets can declare
`format: docx`. The review profile retains comments in YAML, explicit comment
ranges in the body, and the original DOCX for style definitions. Pandoc 3.1+ is
required for conversion; known unsupported features block export.
Applications own custom processing and publication decisions; descriptors do not
run pipelines or endpoint hooks.
See [DOCX and Markdown reviews](docs/processing.md), including migration from
removed execution declarations. Poe is only the repository's development task
runner.
Extracted properties are metadata, not authorization
or approval decisions. Select publication scope explicitly, for example
`fileroute push catalog.yaml --select documentation`.

Catalogs and authentication profile configuration both have model-derived JSON
Schemas. `poe schema-update` regenerates the checked-in files in `schemas/`;
`poe schema-check` detects stale output. `poe schema-export` writes both schemas
under `dist/schemas/`, and stable releases publish both as GitHub Release assets:

- `fileroute-catalog.schema.json` covers catalogs, resources, locations, and links.
- `fileroute-auth-profiles.schema.json` covers named profiles and all supported
  provider/mode combinations, with required settings and field help.

The repository includes VS Code associations and schema hints in YAML templates
for completion and validation. Explicit catalog saves and `auth configure` add
a root `$schema` property to JSON and YAML files when missing, preserving any
existing value. Loading, inspection, and dry runs never rewrite files.
Associations are version-pinned for stable installed packages and local for
source checkouts, whose definitions may not yet be released. YAML profiles also
include a matching editor comment. Associate another YAML file with a released schema
using this editor comment (replace VERSION):

```yaml
# yaml-language-server: $schema=https://github.com/mbkranz/fileroute/releases/download/vVERSION/fileroute-catalog.schema.json
profile: fileroute-catalog
```

For a profile file use `fileroute-auth-profiles.schema.json` instead. Keep
`profile` as the catalog metadata identifier; `$schema` is an independent editor
association, not a runtime validator selector. Fileroute never fetches its URL.
Existing associations are not upgraded automatically; update them explicitly
when you want editor validation against a different release.
See [JSON Schemas and editor assistance](docs/schemas.md) for JSON/YAML starters,
versioned/latest URLs, and field suggestions.
Schema validation covers structural constraints. Runtime checks still validate
case-insensitive name collisions, descriptor paths and cycles, filesystem state,
and operational transfer requirements. Service aliases normalized at runtime may
need canonical spelling for editor validation.

Release preparation regenerates versioned source schemas and saves the complete
bundle under `dist/schemas/` alongside distributions. PyPI receives only
distributions. Retries reuse the saved release artifact and refuse to replace an
existing GitHub schema asset with different bytes.

## Recurring discovery and verified acquisition

For a recurring source inventory, pass the last complete `DiscoveryInventory`
to `fileroute.discovery.discover_report(path, previous=inventory)`. Each observed resource's
`pathProperties` reflects its current remote path, including a renamed ancestor.
Set `matchPathSegments: true` on the catalog source to constrain template depth.
The report retains the provider ID and distinguishes an incomplete scan from a
file missing within a complete scope. Moving between bound collections requires
explicit reassignment. Persist the inventory separately from pull receipts.

Use `fileroute.acquisition.plan_incremental_pull` with selected observations and
`VerifiedContent` records. A SharePoint receipt needs the library's `drive_id`
as well as the item ID for reuse. Older unqualified receipts remain readable
and require a fresh acquisition. When a receipt names a local file, the planner
checks its SHA-256. For an external store, the caller verifies the durable pointer.

Use `SharePointClient.replace_file_if_match(drive_id, expected, content)`
with an observation from `get_file_metadata`. Graph checks the ETag when
opening the upload session. Fileroute checks the item again before uploading
and returns its metadata and version ID only after stable byte readback.

Use `GoogleDriveClient.replace_binary_if_match(expected, content)` with
`observe_drive` for binary files up to 5 MiB. First verify that the target
honors stale If-Match rejection on media PATCH. A changed file requires a
strong ETag. Identical bytes skip the write. The Drive method returns the
verified `SourceObservation` after checking the destination and reading back
the exact bytes. Both methods reconcile a lost
reply by reading the bound ID without replaying the upload. Callers handle
conflicts and unresolved effects before retrying.

### Single-publisher Sheet replacement

Use `drive.current_user_email()` to check the authenticated Drive identity
against the approved publisher. Review inherited editors and managers during
setup and whenever access changes. Limit routine edits to the publisher,
protect the tab against accidental edits and serialize all publishing jobs.
The account check cannot prevent other principals from editing the file.

For a report with one manually maintained tab, bind the numeric IDs and
approved titles. Omit `companion` to require the managed tab alone.

```python
sheet = drive.sheets.worksheet(spreadsheet_id, sheet_id=0)
changed = sheet.refresh_literal_grid(
    "A1:B1000", (("ID", "Status"), ("001", "Pending")),
    title="Report", companion=(42, "Instructions"), confirm=check_inputs,
)
```

Supply a `check_inputs()` callback that raises if the source or destination
changed since approval. It runs after inspection and before any write or
unchanged result. The managed tab must be visible, unfiltered and exactly
the given size. A companion must be a visible grid with the specified ID
and title. Its contents are neither verified nor changed.

`read_literal_grid` checks entered text and blanks. `replace_grid` sends one
value-only update, preserving formatting and clearing `None` cells and unused
trailing rows. `refresh_literal_grid` combines these operations, skips identical
content and verifies the full grid even after an uncertain reply. Recheck Drive
metadata after a change. Reconcile any `WorksheetWriteUnconfirmed` before retrying.
Sheets has no conditional revision check. The request budget is 2 MB.

For Google Drive, import `observe_drive`, `ensure_reserved_binary`, and
`checked_move` from `fileroute.clients.googledrive`. Their original
`fileroute.acquisition` imports remain supported. `acquisition.acquire_verified`
checks the exact file, version, MIME type and optional root lineage around a
download or explicit native export. It returns a `VerifiedReceipt` with the
observation, local file, digest and time after promoting the verified bytes.
`ensure_reserved_binary` checks the reserved ID, MIME type and application
properties. Pass `retain_revision_sha256` to require the expected source
digest, name, parent and remote checksum, retain the exact binary revision
and verify its bytes and binding before use. Otherwise the caller checks
the intended location and bytes before adopting it.
`checked_move` defaults to unsupported. Enable its conditional capability only
after testing stale precondition rejection in the intended provider environment.
A completed move returns the destination readback in `MoveResult.observation`.
Other outcomes leave it unset. The move verifies location. Compare the returned
revision ID and checksum with the expected binary when content identity matters.

For binary files, use `observe_drive(client, file_id).revision_id` to capture
the content revision. Drive's file version can also advance on metadata edits.
`client.read_binary_revision(file_id, revision_id, retain=True)` requests
`keepForever` when needed, verifies retention and reads those specific bytes.
Omit `retain` to read only revisions already retained.
Verify the bytes against your own digest and preserve the file and
revision IDs. Retention consumes storage and is subject to Drive limits.
Native Google Workspace documents require a separate export policy.

## License

Fileroute's code and generated profile schemas are covered by the MIT license
in `LICENSE`. Resources referenced by user catalogs retain their own terms.

## Migrating Python callers

Use `plan_push` and `push` for ordinary file publication, including a single file.
Review the destination, profile and conversion in the plan. Push stages the
prepared bytes and checks scopes and aliases before uploading. A successful
ordinary upload is a transport acknowledgement. Use provider operations for
conditional changes or a verified release. Import Drive observations, moves and
reserved writes from `fileroute.clients.googledrive`. Catch
`fileroute.exceptions.WriteUnconfirmed` before general provider errors and
reconcile the recorded identity before deciding whether another write is safe.

Use `with GoogleDriveClient.open(profile) as client` to own a client. Omit the
profile for default credentials. Pass `config_path` only with a named profile.
Sign-in prompts require `interactive=True`.

Use `managed_clients` to share one client per class and profile. Request
preflight when the entire batch must authenticate before the first operation.

```python
from fileroute.clients import managed_clients
from fileroute.clients.s3 import S3Client
from fileroute.transfer import push

with managed_clients(preflight=[(S3Client, "writer")]) as get_client:
    writer = get_client(S3Client, "writer")
    # A plan using the writer profile borrows this same client.
    receipts = push(plan, get_client=get_client)
```

For a dynamic catalog, use `get_client(client_class_for(service), profile)`.
Both `open` and `managed_clients` accept `validate_profile(name, profile)`.
The callback checks the same named configuration used for authentication.
Raise an exception to reject it. Default credentials skip this callback.
Use `ClientResolver` from `fileroute.clients` to annotate a borrowed lookup.
For login, `authenticate_profile(name, expected_provider=...)` rejects a
provider mismatch before opening credentials.
A scope closes its clients on exit and rejects later lookups. Standalone
`push(plan)` owns its clients. Both paths preflight all selected profiles.

Use `S3Client.open()` for the default AWS credentials. The `S3Client(client=sdk)`
constructor borrows an existing SDK client unless `owns_client=True`.

Use the `SharePointClient`, `SharePointItem` and `SharePointList` spellings.
Call `get_by_url(url)` for a web address or `get_item(location)` for a
structured locator. Use `fileroute auth check` for credential checks.

Use `plan_push` to construct entries. An exact file has `relative=None`.
A folder upload has a child path. A plan freezes its locations, boundaries
and named profile references. To change a destination, edit the catalog and
plan again. Credentials and local file contents are loaded at execution. SharePoint filenames are compared without
regard to case. IDs and S3 keys retain their exact spelling.

A SharePoint `read_current(location)` returns content with bounded
audit metadata checked against the same item, parent and ETag after reading.
For version evidence pass the prior file metadata as `expected` to
`download_current_version`. S3 `download_object(bucket, key, destination)`
takes a literal inventory key and replaces the destination only after success.

Form planners implement only `plan(schema, target)`. Create requires an
unbound target and a recorder. Use `verify` for bound targets. For separate
SharePoint approval steps, call `session.create_list(record=save_id)` on the
configured session, then review `session.plan()` before applying that plan.
The discriminator controls Google routing and SharePoint choices. Required
answers apply per Google section and across common required list fields.
Enforce branch-specific and pattern constraints when accepting responses.
