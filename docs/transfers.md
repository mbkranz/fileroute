# Transfers

`pull` reads one remote source into each artifact's local `path`. `push`
publishes the file at `path` to **every** target. They are separate operations.
The built-in [DOCX/Markdown review profile](processing.md) is inferred from a
DOCX source/target and Markdown local `path`: pull imports the review and push
restores DOCX. Other transfers preserve bytes. Custom processing remains ordinary
application code; there are no endpoint hooks or conversion commands.

```bash
uv run fileroute pull config/fileroute.yaml --dry-run
uv run fileroute push config/fileroute.yaml --dry-run
```

Use `--select NAME` with either command to transfer one resource or a catalog
and its descendants. Names, qualified names, JSON Pointers, and exact JSONPaths
shown by `fileroute list` work. Select the owning resource or catalog rather
than a source or target location. Without `--select`, all eligible entries are
planned. A selected plan checks only its relevant entries before authentication;
inherited targets and relative paths still apply. `--dry-run` checks the same
selected plan without transferring files.

See the exact [`pull`](cli.md#fileroute-pull) and
[`push`](cli.md#fileroute-push) options in the CLI reference.

| Direction | SharePoint | Google Drive | S3 |
| --- | --- | --- | --- |
| Remote source for `pull` | Supported | Supported | Supported |
| Publication target for `push` | Supported | Supported | Explicit file targets |

Descriptors and diagrams may include unsupported publication targets. However,
`push --dry-run` fails planning if any target in its selected scope is
unsupported; it does not partially publish to supported targets. Select an
unrelated resource or catalog to leave an unsupported target outside the plan.
Offline `resolve`, `diagram`, and dry runs do not authenticate or inspect remote
permissions. `resolve --online` reads provider metadata to verify locations.

## Authentication profiles

Use `--profile NAME` with `discover`, `pull`, `push`, or `resolve --online`
to select a default identity for that invocation. A source or target's `authProfile` wins
over that default. Without either, the provider's existing environment/SDK
configuration applies. A named profile must match the location's provider;
there is no fallback to a different identity when it fails.

```bash
uv run fileroute pull config/fileroute.yaml --profile work-reader
uv run fileroute resolve config/fileroute.yaml --online --profile work-reader
```

For mixed providers or different accounts, set `authProfile` on each relevant
location. Clients are isolated by provider and profile, including inherited
targets. Named-profile transfers use saved credentials without opening a
browser; run the provider's `auth login` command when sign-in is required.
Offline resolution, diagrams, and dry runs do not read profile configuration
or validate remote access. See [Authentication](authentication.md).

## Push

- Catalog targets identify existing remote folders. Children inherit them
  using paths relative to the declaring catalog's composed directory. A catalog
  inherits its parent's directory. The outermost default is the working root.
- An explicit child `targets` map replaces inherited targets. `targets: {}`
  disables publication for it and its descendants unless a descendant
  declares its own targets.
- An ordinary push publishes registered resources only. For a whole directory, select one childless catalog with an authored path and folder target using `--select NAME --recursive`. Preview it with `--dry-run`.
- An explicit resource target is an exact file URL. SharePoint URLs can rename
  the file. Google Drive file URLs update that exact ID and keep its remote
  name; the target must already exist. Set `entityType: Directory` to append
  the local filename to a folder target. Google Drive `/folders/ID` URLs are
  recognized as folder targets without an explicit entity type.
- A DOCX target for a Markdown resource prepares DOCX from the review profile.
  A folder target with `format: docx` also changes the published `.md` suffix to
  `.docx`; without a format hint it retains the local filename and bytes.
- Multiple targets receive independently prepared copies. Conflicting files aimed at one
  destination fail before transfer.

The planner validates local inputs and target support before authentication.
SharePoint execution creates missing child folders and creates/replaces files;
it never deletes remote files. Files above Microsoft Graph's 250 MB
single-request limit fail planning for unchanged transfers; converted output is
checked during preparation. Push stages every payload before the first upload.
The input path in the receipt identifies the authored file. The output SHA-256
identifies the bytes supplied to the provider, including when the input changes
during the batch. Use `--run-dir` to retain prepared outputs and per-target
receipts. Otherwise the staging paths expire when the run ends. A lost response
records an unknown outcome for that upload and preserves completed receipts.
For a folder target enriched by `resolve --online --write`, push uses its
`driveId` and `serviceId` directly. An exact file target uses its parent folder
path on SharePoint. Google Drive instead updates the saved file ID directly.

### S3 publication

Set an explicit target on a resource with the full S3 object key. S3
publication requires a file target. Folder targets and targets inherited
from a catalog are rejected during planning.

```yaml
resources:
  schema:
    path: artifacts/v16.json
    targets:
      archive:
        uri: s3://example-bucket/schemas/v16.json
        authProfile: archive-writer
```

Save the descriptor as `config/publish.yaml` and configure the named S3
profile. With `artifacts/v16.json` present, run these commands from the
project root using a Fileroute installation with S3 push support.

```bash
uv run fileroute push config/publish.yaml --dry-run
uv run fileroute push config/publish.yaml
```

The dry run shows the exact bucket and key offline. A target ending in `v%20.json`
uses the literal key suffix `v%20.json`. Each push writes the prepared bytes to that key
and sets the content type from the key's filename. If the key already exists,
the upload replaces its current contents. See [S3 authentication](authentication.md#s3-and-aws-profiles)
for configuring the named profile.

### Google Drive publication

The destination folder must exist. A folder target creates missing child
folders, then creates or replaces the named binary file. A repeated push
updates the same file ID. Google Drive permits duplicate names in one folder;
Fileroute refuses to choose among duplicate files or folders. Use an exact
file URL when you need to disambiguate an existing file. Native Google Docs,
Sheets, shortcuts, and folders cannot be replaced with binary file content.
Remote files absent from the plan are never deleted.

```yaml
catalogs:
  docs:
    path: docs/_output
    targets:
      release_folder:
        uri: https://drive.google.com/drive/folders/FOLDER_ID
    resources:
      summary:
        path: reports/summary.pdf
```

For a path-based target, specify the namespace explicitly, for example
`path: Reports`, `serviceType: GoogleDrive`, `drive: My Drive`, and
`entityType: Directory`. A shared drive name or `driveId` works too. The
planner remains offline: `--dry-run` can show the folder and relative file
path, but only execution can tell whether a file will be created or updated.
Small files use multipart upload; files above 5 MiB use a streaming resumable
upload. Existing Google OAuth credentials need write access to the target;
the configured `drive` scope covers arbitrary accessible files, while
`drive.file` is limited to files the app created or the user opened with it.

## Discover and pull

| Command | Use it when | Result |
| --- | --- | --- |
| `fileroute discover` | You know a remote root and a `resourcePathTemplate`. | Finds remote files and builds a catalog. With `--output`, it saves a catalog of sources and local destinations. Does not download file contents. |
| `fileroute pull` | You have a catalog with concrete sources and local paths. | Downloads the listed artifacts to those paths. |

Pull an authored catalog directly when the sources are already known. For a
catalog with a templated source, run
`fileroute discover catalog.yaml --select NAME --output matches.yaml`, then
`fileroute pull matches.yaml` from the same working root. The saved catalog uses
concrete file identities and carries the effective source auth profile, when
one was selected. A concrete resource can be pulled independently with its own
selector. Save the discovery output separately from the files it will pull.
See the [discovery walkthrough](use-cases.md#discover-files-and-pull-a-concrete-catalog).

`discover --dry-run` previews the remote roots, templates, and local roots
offline. `pull --dry-run` previews the transfers in a concrete catalog offline.

### If you know Git

`fileroute discover` is closest to [`git ls-remote`][git-ls-remote], which lists
remote refs and their commit IDs. Discovery can also save those matches as a
Fileroute catalog. [`git fetch`][git-fetch] downloads Git objects and refs into
the local repository, and [`git pull`][git-pull] then integrates fetched changes
into the current branch. `fileroute pull` downloads artifact contents to the
local paths declared in the catalog.

[git-ls-remote]: https://git-scm.com/docs/git-ls-remote
[git-fetch]: https://git-scm.com/docs/git-fetch
[git-pull]: https://git-scm.com/docs/git-pull

## Pull

An ordinary pull materializes registered resources. Use `--select NAME --recursive` for a deliberate whole-directory copy from a childless catalog with a declared path and source. Targets never affect retrieval. Multiple
sources may describe a transformation, so `pull` refuses to choose among
them. A local `.qmd` source is provenance, not a download request: build
the artifact using its authoring tool, then push it.

Pull dry runs plan remote directories as units. Execution enumerates the
remote files and checks their paths before writing; it replaces existing
local files at planned paths. Use separate retrieval and publication
catalogs when their source semantics differ.
Pull uses the one authoritative source locator (`path`, `uri`, or `serviceId`).
When multiple are present, `locateBy` selects one. A stale companion never
changes what gets downloaded or rescues a failed lookup. See
[source locators](descriptors.md#source-locators).

Plain pull does not edit descriptors. Python receipts, CLI `--format json`, and
retained run receipts include `source_id`, `source_url`, and, when confirmed,
`source_path` with its provider namespace in `source_scope`. A replacement at a
bound path reports the new ID. An ID-based read can report a moved path, or no
path if the provider cannot verify it.

Use `pull --write` to acquire files and save the observations from that
acquisition, without a separate metadata-only lookup:

```bash
uv run fileroute pull catalog.yaml --write
uv run fileroute pull catalog.yaml --select report --write --format json --run-dir runs
```

Writeback refreshes the source's observed `serviceId`, provider scope, `path`,
and `uri` while preserving its authoritative locator, `locateBy`, custom
metadata, and authentication profile. A path-bound source remains path-bound;
an ID-bound source remains ID-bound. Only pulled sources in their physical
origin files are changed; linked catalogs remain links and unrelated sources
and targets are untouched. YAML comments and existing `$schema` values survive.
If the selected source binding or authentication profile changes during
acquisition, writeback refuses to overwrite it.

Each successfully acquired source gets `lastPullDateTime`, a timezone-aware
UTC timestamp in RFC 3339 form. It records local completion after download,
verification, conversion, and output hashing, not the provider's modification
time. A directory source is saved only after every enumerated file succeeds;
an empty directory is materialized and counts as a successful acquisition.
Failures leave that source's previous timestamp unchanged. Earlier completed
sources stay recorded if a later download fails. `--write --dry-run` remains
offline and never writes files.

Receipts include `completed_at`, `metadata_written`, and `metadata_error`.
A descriptor save failure does not undo successful downloads or prevent
remaining acquisitions: their outcome stays `complete`, with the persistence
error reported separately. The CLI exits nonzero if any metadata save fails;
JSON and retained receipts still describe the successful acquisitions.
Python callers use `pull(plan_pull(path), write=True)` and inspect
`metadata_error` in returned receipts. `write=True` requires origins from
`plan_pull`. A timestamp alone is not proof that a particular machine's local
copy is current.

`resolve --online --write` remains the metadata-only operation when no
acquisition is needed.

A DOCX source and `.md`/`.markdown` local path trigger review import. Downloaded
bytes are staged first, and a failed conversion preserves the previous Markdown.
The retained original and images live beside the Markdown in its asset directory.
Receipts record original and resulting hashes, the actual conversion, and known
unsupported features. Directory pulls keep their existing filenames and bytes.
Dry runs infer formats from the authoritative address or a location `format`
hint. Opaque locators can be resolved from the item's name/export metadata
during execution. Exact Google Drive target URLs use the existing binary file's
name when no format hint is given. Provider-native exports still use the
[provider's export formats](https://developers.google.com/workspace/drive/api/guides/ref-export-formats).

See [Use cases](use-cases.md) for runnable and metadata-only examples.


### Collection membership and provider checks

Omitted and null mappings inherit the nearest named collection. An empty map
opts out until a descendant redeclares a permitted name. A nonempty map
replaces the inherited mapping. Every enclosing named folder remains a
boundary. Child-relative paths start at the declaring catalog. Selection keeps
that context. Discovery registers members separately from pull and push.
Use `resolve --select NAME` to inspect the declaring route and child path.
Inherited pulls return receipts. Observation write-back requires an explicit
source on the resource. S3 publication requires an explicit object key.

Offline plans check names, local paths and available namespace information.
Online checks verify ancestry and existing parents before writes. Drive and
SharePoint do not atomically lock an entire hierarchy against concurrent moves.

### Verified SharePoint handoffs

`SharepointClient.create_file_verified(drive_id, folder_id, name, content)`
accepts immutable nonempty bytes. It returns the verified item, including on
an exact-match retry. A conflict has HTTP status 409. An uncertain write raises
`SharepointWriteUnconfirmed`. The caller owns the session and recovery decision.
`download_version(drive_id, item_id, version_id)` returns the selected metadata
and original bytes. Select a retrievable historical version when Graph refuses
the current version. The method never reads latest content as a fallback.
