# Descriptors

A descriptor is a local YAML or JSON `Catalog`. Its `catalogs`, `resources`,
`sources`, and `targets` are keyed by registered names. The registered name
appears once as the map key. `CatalogLink` composes another catalog file through
`descriptor`. `Location` records upstream provenance or a publication destination.

```yaml
profile: fileroute-catalog
catalogs:
  documentation:
    path: docs/_output
    targets:
      published_guides:
        uri: https://contoso.sharepoint.com/sites/dev/Shared%20Documents/Docs
        serviceType: SharePoint
    resources:
      guide:
        path: guide.docx
        sources:
          quarto_draft:
            path: docs/guide.qmd
      internal:
        path: internal.docx
        targets: {}
  research:
    descriptor: catalogs/research.yaml
```

Build the guide with Quarto before pushing it. `internal` opts out of publication.
The research file is another catalog document with the same keyed structure;
its root is registered as `research` by the parent key. It does not repeat that
name. Root descriptors may have a `title` for display.

## Fields and identity

| Field | Meaning |
| --- | --- |
| `profile` | Optional catalog profile label (defaults to `fileroute-catalog`) |
| `catalogs`, `resources` | Maps of registered names to catalogs/links or resources |
| `descriptor` | Link to another **local catalog document**, relative to the containing file |
| Catalog/resource `path` | Artifact or directory relative to the containing catalog. The root catalog starts at the transfer working root. |
| `sources`, `targets` | Maps of registered location identifiers. In either direction omitted or null mappings inherit, while `{}` opts out. |
| `meta` | Optional custom metadata object with string keys and nested JSON values |
| Source `path` | Local provenance or a human-readable path within the provider namespace |
| Source `uri` | Absolute provider URI or external provenance link |
| Target `uri`, `path`, `serviceId` | Absolute address, scoped provider path, or stable identity. Use `locateBy` to select among multiple locators. |
| `serviceType` | Location provider: `GoogleDrive`, `SharePoint`, or `S3` |
| `authProfile` | Optional named authentication profile for this location; overrides the invocation's `--profile` |
| `serviceId`, `entityType` | Provider-native item ID and file/directory/container type |
| `locateBy` | Selects `path`, `uri`, or `serviceId` when a source or target has multiple locators |
| `site`, `siteId`, `drive`, `driveId`, `bucket` | Provider namespace metadata |
| `rootId` | Google Drive folder ID for a folder-relative path |

Descriptors record artifacts and locations without a general processing language.
A resource's `format` describes its bytes. The built-in DOCX/Markdown review
conversion is inferred from a DOCX source/target and a Markdown local `path`.
A location's optional `format` supplies the file format for an opaque URL, or the
desired child format for a folder target. For other transformations, use ordinary
Python operations and catalog the resulting artifacts when useful; see
[DOCX and Markdown reviews](processing.md).

Catalogs, resources, locations, and descriptor links reject unknown fields.
Use `path` for the catalog directory. Catalogs also accept the case-sensitive
input alias `basePath`. If both fields appear, their values must agree.
Saving writes `path`. The alias applies only to catalogs.
Put custom properties such as `steps`, `params`, `type`, or `kwargs` inside
`meta`. Custom values are preserved on save and have no effect on discovery,
provider resolution, or transfers. Discovery's recorded provider observations
use the defined `discovery` object on locations.

Names match `[A-Za-z_][A-Za-z0-9_-]*`. Use `title` for spaces and punctuation.
Names are case-insensitive for lookup and cannot collide within one parent,
including across its resource and catalog maps. Names reused under different
parents are addressed by a qualified name such as `documentation.guide`.
A bare name works when unique. Links cannot mix `descriptor` with inline fields.
Source and target identifiers are unique within their respective maps,
case-insensitively. Use the authored spelling in structural selectors. The location key
identifies a named route. Reuse its exact spelling when overriding a route
inside a collection. It does not select a provider or credentials.

YAML comments, styles, and mapping order are preserved where practical.
Custom tags such as `!include` are rejected. `profile` is a label, not a
network-fetched schema. `$schema` independently associates an editor schema.
Migration preserves existing editor associations. The format uses Data Package and
OpenMetadata vocabulary but is not an implementation of their full schemas.

## Discover and select

`activate` selects a descriptor file. Explicit paths override the active/default
file. Use registered names for routine operations:

```bash
fileroute activate config/fileroute.yaml
fileroute list
fileroute list --kind resource --format json
fileroute list --select documentation.guide
fileroute resolve --select documentation.guide
fileroute update --select documentation.guide --title "Guide"
fileroute add appendix --parent documentation --path appendix.docx
```

The `add --source` and `--target` shortcuts register the location as `source`
or `target`, respectively. Supply a keyed JSON object with `--sources` or
`--targets` to choose your own identifiers.

The positional argument of `list` and `resolve` is always a descriptor **file**;
`--select` chooses an entry within it. `list` shows exact names, qualified names,
structural selectors, and origin files. JSON retains the `entities`, `selectors`,
and `locations` arrays and adds registered names, kinds, and source addresses.
A catalog can involve several services, so it has no single provider identity.
`pull` and `push` also accept `--select` for one resource or catalog. A catalog
includes its descendants, including linked catalogs; locations cannot be
transferred individually. Both directions retain ancestor routes and path anchors.
If the same name identifies a top-level catalog and a nested entry, select
the top-level catalog by its JSON Pointer, for example `/catalogs/reports`.

Exact JSONPath and JSON Pointer addresses remain available:

```bash
fileroute list --select 'catalogs.documentation.resources.guide'
fileroute update --select '$.catalogs.documentation.targets.published_guides' --drive-id 'b!ABC'
fileroute list --select '/catalogs/documentation/resources/guide'
```

Edit inherited routes on their declaring catalog. The leading `$` is optional.
Quoted keys such as `$['resources']['monthly-report']` work. CLI selectors
address whole locations by key. For example,
`$.catalogs.documentation.resources.guide.sources.quarto_draft` selects the
source whose `path` is `docs/guide.qmd`. Use `fileroute list` to copy exact
addresses.
Registered names take precedence over rootless structural syntax. Use the explicit
`$`/Pointer address shown by `list` to request a structural address unambiguously.

## Remote source templates

Give each discovery catalog a local `path` and exactly one source. Its
authoritative source locator identifies a remote folder or S3 prefix, and its
`resourcePathTemplate` matches the entire case-sensitive path below that root.
Named fields become `pathProperties`. For example,
`{survey_id}/definition_v{revision:d}.json` captures an integer revision.

Discovery catalogs are input-only. Set `targets: {}` to clear inherited targets.
Use `--select` to scope discovery to a catalog and its descendants. When exporting with
`--output`, each selected root must yield a match. A complete reconciliation
can return zero matches without deleting registered resources. Duplicate local paths or
catalog names stop discovery before it saves a catalog.

Supported source URIs infer the provider. Scoped paths require `serviceType` and its
namespace, such as an S3 `bucket`. Use a trailing slash for a directory-style S3
prefix.

The Catalog's own `resourcePathTemplate` describes local artifact paths.
Source templates belong to Catalog sources and accept relative patterns. The
generated catalog records each matched file and its captures. See the
[discovery walkthrough](use-cases.md#discover-files-and-pull-a-concrete-catalog).

## Linked files and write boundaries

Links resolve relative to each containing file and cannot escape its directory.
Canonical paths detect cycles, including symlink aliases. Reusing the same child
under different registered names is allowed. Each linked root inherits the artifact
directory of the catalog that includes it. Inside a catalog with `path: build`, a
linked catalog with `path: schemas` and a resource with `path: survey.json` give
`build/schemas/survey.json` under the transfer working root. Omit a catalog
path to inherit its parent directory. Provider locators keep their own scope.
Use `resolve --select` to see both the authored `artifactPath` and composed
`effectivePath`. Transfers reject traversal, absolute paths and symlinks.

Normal load/save keeps links authored. Read-only listing and planning expand
links and retain the physical origin of every entry. Expanded views cannot be
saved directly. `list` reports the source-file selector for linked entries.
`update` and `add --parent` operate on the chosen physical file: use the child
file explicitly to edit inside it.

`resolve FILE --write` edits only FILE and preserves child links.
`resolve FILE --select NAME --write` edits only the selected entry's **origin
file**, identified in the JSON response. A selected catalog writes its authored
subtree while preserving deeper links. For a resource, `sourceCounterparts` and
`targetCounterparts` report each declaring catalog or resource (`declaredAt`),
the derived child path (`relativePath`) and whether provider verification is
needed. `effectiveTargets` retains the target mapping. Writeback leaves
inherited routes on their declaring catalog.

## Location resolution

`resolve` previews normalized JSON offline. It parses supported `s3://`, Google
Drive/Docs, and SharePoint locators while preserving the authoritative address.
A scoped remote path needs a provider and namespace:

```yaml
path: Reports/a.docx
serviceType: SharePoint
site: Facilities
drive: Shared Documents
```

For Google Drive use `drive`, `driveId`, or a source-specific `rootId`; for S3
use `bucket`. Offline resolution can infer observations from the address, but
does not verify that a remote item exists. Resolved targets preserve the authored locator.
Local file provenance and ordinary web citations may be provider-less sources;
they cannot be pulled. Resolution never searches all sites or drives to guess
which location you meant.

Locations may select different identities, including two accounts of the same
provider, by setting `authProfile`. Inherited routes retain their profile.
Profile names are case-sensitive, contain 1–64 ASCII letters, digits, `.`, `_` or `-`,
and start with a letter or digit. The catalog's top-level `profile` field remains
the metadata profile label; it does not select credentials.

```yaml
resources:
  report:
    path: artifacts/report.csv
    sources:
      reporting_export:
        uri: https://contoso.sharepoint.com/sites/data/Shared%20Documents/report.csv
        authProfile: work-reader
    targets:
      partner_dropoff:
        uri: https://drive.google.com/drive/folders/FOLDER_ID
        authProfile: partner-writer
```

This descriptor can be inspected and planned without either profile being
configured. Actual transfers and online resolution require the selected profile
to exist locally and match the location's provider. See
[Authentication](authentication.md) for configuration and precedence.

```bash
fileroute resolve config/fileroute.yaml
fileroute resolve config/fileroute.yaml --online --write
fileroute resolve config/fileroute.yaml --select report --online
```

`--online` uses configured credentials to verify remote metadata; it never transfers
content. Offline resolution and `list` do not authenticate. Selected output separates
`artifactPath`, `referenceDescriptor`, origin file, and reference chain. Provider
IDs remain optional; transfer planning resolves relevant locations in memory.
An S3 directory prefix should end in `/` to distinguish it from an object key.

<a id="google-drive-source-bindings"></a>
<a id="source-locators-and-bindings"></a>

### Source locators

For a file or directory source, one locator is enough. If you include more than
one, set `locateBy` to the name of one of the populated fields. A failed lookup
fails the operation even when another locator is available. The selected
locator and the scope required to interpret it stay fixed during resolution.

| `locateBy` | Lookup |
| --- | --- |
| `serviceId` | Follow the provider's item ID even after a rename or move, where the provider's ID permits it. The displayed `path` and `uri` may change. |
| `path` | Look up the current item at this path within the declared scope. A replacement changes the observed `serviceId` and possibly the `uri`. |
| `uri` | Follow the address encoded by the URI, such as a Google Drive file ID or a SharePoint library path. The authored URI is preserved exactly. |

- **Google Drive:** `serviceId` requires `serviceType: GoogleDrive` but no
  parent or drive. A `path` needs `drive` (including `My Drive`), `driveId`, or a
  folder `rootId`. When `rootId` is set, the path is relative to that folder.
  Any ambiguous path segment fails lookup. If a folder can no longer be
  inspected, an ID lookup can still succeed without a verified path.
- **SharePoint:** `serviceId` and `path` require `serviceType: SharePoint` and
  either `driveId` or `site`/`siteId` with `drive`. Item IDs are unique only
  within a drive. A URI identifies its tenant, site, library, and path.
- **S3:** `path` is the exact key in `bucket`; it isn't normalized as a
  filesystem path. `serviceId` has the form `bucket:key`. Both require
  `serviceType: S3`. Use a bucket root or a prefix ending in `/` for a directory.
  If a file key ends in `/`, specify `entityType: File`. Percent-encode URI key
  delimiters (`?`, `#`, `%`, `+`, `:`); the URI path is decoded once.

```yaml
resources:
  report:
    path: artifacts/report.docx
    sources:
      monthly_report:
        serviceType: GoogleDrive
        locateBy: serviceId
        serviceId: FILE_ID
        rootId: FOLDER_ID
        path: monthly/report.docx
        uri: https://drive.google.com/file/d/FILE_ID/view
```

Here `rootId` and `path` record where the file was observed. With `locateBy: path`,
they control lookup, and a replacement yields a new observed ID.
`resolve --online --write` refreshes observations or removes an unverified path.
Plain `pull` reports the item it read without editing the descriptor.
`pull --write` persists those acquisition observations and a successful
`lastPullDateTime` in the source's physical origin file, without changing its
selected locator. The timestamp is local acquisition history, not the remote
modification time. See [Pull writeback](transfers.md#pull). Use
`fileroute update --select /resources/report/sources/monthly_report --locate-by path` to
switch the example source to path lookup.

## Migrate the old format

Use explicit migration for source and target lists, custom properties outside
`meta`, and earlier formats with URLs in source `path`, source `remotePath`,
implicit lookup order, the retired `binding.by` selector, or `$ref` links.

```bash
fileroute migrate config/fileroute.yaml migrated/ --input-paths working-root --dry-run
fileroute migrate config/fileroute.yaml migrated/ --input-paths working-root
fileroute list migrated/fileroute.yaml
```

The command converts the whole linked file graph, preserves separate child files,
and reports every source/output path, registered catalog or resource name, and link. Output must be
a new directory. Conversion stages and validates all files before publishing the
directory atomically; inputs remain untouched. Shared children are written once.
For a location list item, migration uses an explicit `name` if present. Otherwise
it uses the known provider (`sharepoint`, `googledrive`, or `s3`) or `local`
for a local provenance path. Add distinct `name` fields to colliding items,
or give an unrecognized location an explicit name. For example:

```yaml
targets:
  - name: monthly
    uri: https://drive.google.com/drive/folders/MONTHLY
  - name: archive
    uri: https://drive.google.com/drive/folders/ARCHIVE
```

These targets become `targets.monthly` and `targets.archive`. An empty legacy
target list becomes `targets: {}`. Missing and null targets still inherit.
Previously accepted custom properties move into `meta`. If the same key exists
there, reconcile the two values and rerun. Fix likely operational misspellings
before migrating. For example, replace a catalog's `basepath` with `path`.
If a flagged property is intentional custom metadata, move it into `meta`
yourself.

Migration moves source URLs to `uri`, keeps usable paths,
and writes the selected field as `locateBy`, for example converting
`binding: {by: [path]}` to `locateBy: path`. It may re-encode a legacy S3 URL to
preserve the exact key that was read. Ambiguous source addresses (for example a
conflicting S3 key/ID or an unscoped SharePoint ID) report the physical file and
source selector. Correct them before rerunning. Root `name` becomes `title`
when no title was supplied and moves into `meta` otherwise.

The example assumes a working-root-relative input. For ambiguous nested paths, pass `--input-paths working-root` for a legacy
graph or `--input-paths parent-relative` to preserve current paths, including
repeated directory names. Python callers pass `input_paths` to `migrate`.
The choice applies across links. A versioned v0.4.1 schema identifies
parent-relative input automatically.

Migration converts working-root-relative paths from 0.3.0 and earlier to paths
relative to each containing catalog, including linked documents. If a child
artifact lies outside its catalog directory, move the entry to a common parent
before migrating. Catalogs authored with `basePath` already use parent-relative
paths. Migration canonicalizes that field and preserves child paths throughout
the subtree, including across descriptor links. Run transfers
from the original project working root or supply `root` through the Python API.
Historical pre-`path`/`sources`/`targets` descriptor shapes are intentionally
not carried forward as a second compatibility layer.

## Python API

```python
from fileroute import Catalog, Resource, Location
from fileroute.descriptor import save, load, find, resolve_selection

catalog = Catalog(resources={
    "guide": Resource(
        path="docs/guide.docx",
        sources={"quarto_draft": Location(path="docs/guide.qmd")},
        targets={"mirrored_guide_on_spo": Location(
            uri="https://contoso.sharepoint.com/sites/dev/Docs/guide.docx",
            serviceType="SharePoint",
        )},
    ),
})
save(catalog, "config/fileroute.yaml")
assert find(load("config/fileroute.yaml"), "guide").path == "docs/guide.docx"
assert catalog.resources["guide"].sources["quarto_draft"].path == "docs/guide.qmd"
selection = resolve_selection("config/fileroute.yaml", "guide")
print(selection.as_dict())
```

Python attributes use snake_case; descriptor location fields use camelCase.
For a source or target URL, use `Location(uri=...)`. Keep
`path` for local provenance and scoped remote paths. Replace source
`remote_path` with `path`. Set `locate_by="path"` on `Location` to select
the scoped path when retaining multiple locators.
`location.service_type` is the authoritative enum after resolution. See the
generated [API reference](api.md), [CLI reference](cli.md), [Transfers](transfers.md),
and [Diagrams](diagram.md).

## Root catalogs and path templates

A root `catalog.yaml` (also `.yml` or `.json`) is discovered after an explicitly
activated descriptor and before `resources/descriptor.*`. Explicit arguments win.
No parent-directory search is performed, and stale activations remain errors.

`resourcePathTemplate` (input alias `pathTemplate`) describes a naming pattern.
During resolution, named fields are extracted with the `parse` library into
each Resource's `pathProperties` dictionary (`path_properties` in Python).
Relative templates match within the declaring catalog's composed directory; absolute
paths and URI templates match the whole resource path. The nearest template
applies to descendant resources, with child templates replacing inherited ones.

```yaml
pathTemplate: "drive://test/{var1}/{var2}/file1.csv"
resources:
  file1:
    path: "drive://test/xx/yy/file1.csv"
```

Resolving this catalog yields `pathProperties: {var1: xx, var2: yy}` for `file1`.
Templates require a complete path match, including any literal filename. `{filename}` captures a varying
filename. Matching is case-sensitive and supports typed named captures such as
`{revision:d}`. Anonymous captures do not become properties.

Loading does not calculate properties. `resolve` returns a copy with calculated
properties, and `fileroute resolve --write` persists them in the physical origin
descriptor. With a template, resolution replaces properties and a nonmatch
clears them to `{}`; without one, authored properties survive. Saved templates
use `resourcePathTemplate`; specifying unequal values for both input aliases is
an error. Transfers neither expand the template nor replace concrete paths,
and extracted metadata does not establish authorization or approval.

Stable releases attach `fileroute-catalog.schema.json`, generated from these
models. Associate its versioned GitHub asset URL using a YAML language-server
comment, retaining `profile: fileroute-catalog` as document data. Editor validation
covers structural constraints; runtime checks still cover name collisions,
local descriptor validity, filesystem state, and operational requirements.

The repository templates include local schema hints, and VS Code settings
associate known catalog filenames with the checked-in schema. See
[JSON Schemas and editor assistance](schemas.md) for field completion, JSON
associations, version pinning, and the authentication-profile schema.

For a resource observed through source discovery, the source template determines
`pathProperties`. A move or an ancestor rename updates the captures even if the
local artifact path is pinned and the immediate parent ID is unchanged.
Set `matchPathSegments: true` on the source to require one path component per
template segment. For example, `{stage}/{filename}` then matches `Ready/form`
and excludes `Ready/archive/form`. The filename may be extensionless.

Discovery binds generated sources by scoped ID and records the observed path and
URI when available. Reconciliation follows the selected locator. A rename or
move can refresh a source located by ID, while a replacement refreshes the ID
for a source located by path. Registered names and local artifact paths are preserved.

A qualified resource key identifies its registration. A catalog declares
shared routes. A resource may replace inherited routes within the enclosing
named folders. An empty mapping stops inheritance without removing those
boundaries. Keep inherited locations on the declaring catalog. A discovered
provider ID identifies the remote file, and a transfer receipt records the
outcome for its bytes.

Discovery checks enclosing folders before listing a selected root. A selected
scan cannot claim another catalog's registered binding. To move a registration
across collection boundaries, explicitly move the entry and review its local
path and source binding before rescanning. Within a collection a rename keeps
the registered key and local path. If a narrower template excludes a previous
path, the observation is `unknown`, even after a prior write.

Concrete output and reconciliation use the same metadata scan. Concrete output
requires at least one match per selected scope; reconciliation can report a
complete empty scope without deleting registered resources. Neither downloads
content. Only an explicitly requested, complete reconciliation may be written.

Recurring callers can pass the last complete `DiscoveryInventory` to
`discover_report`. A partial scan includes its positive observations and yields
no replacement inventory. Inventory is metadata only. Supply a verified content
receipt to `plan_incremental_pull` when the corresponding bytes or durable
artifact reference have been verified at the consumer.
