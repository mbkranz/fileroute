# Release notes

## Unreleased

**Check existing automation before upgrading.** An ordinary pull or push now
uses registered resources only. Review childless directories in the migration
report (`directoryReview`). Register files individually or explicitly choose
a [recursive copy](transfers.md#collection-membership-and-provider-checks).
Review both directions with `--dry-run` using the original working root.

- Sources now inherit as targets do. Explicitly opt out locally generated files
  with `sources: {}`. Child routes must respect enclosing named folders.
  [See a complete example](use-cases.md#transfer-only-registered-files).
- Use `uri`, scoped `path` or `serviceId` for targets. When retaining several
  locators, set `locateBy`. Use a matching [catalog schema](schemas.md).
- Discovery retains folder boundaries. Reassign cross-collection moves
  explicitly. A narrower template can leave prior observations `unknown`.
- For ambiguous nested paths, [migration](descriptors.md#migrate-the-old-format)
  needs `--input-paths working-root` or `--input-paths parent-relative`.
- Use [verified SharePoint handoffs](transfers.md#verified-sharepoint-handoffs)
  for create-only uploads and exact historical versions. Users of the preview
  `create_file_verified` method should switch to `item, created = client.create_file_if_absent(..., verify_content=True)`
  to retain exact byte checks. The default checks identity and location only.
  Check ownership when `created` is false. For incremental reuse,
  qualify a SharePoint item with its drive ID. Drive helpers are available in
  `fileroute.clients.googledrive` and through their existing acquisition imports.

## 0.4.1

Explicit saves add missing schema associations. [Pull writeback](transfers.md#pull)
can record observed source locations and completion times in their owning files.

## 0.4.0

Catalog and resource paths now compose through their parents, including across
descriptor links. A resource under `path: data` uses `path: report.csv` for
the artifact at `data/report.csv`. Preview conversion of existing descriptors
with `fileroute migrate OLD_DESCRIPTOR NEW_DIRECTORY --dry-run`.
Catalogs accept `basePath` as an input alias and save it as `path`. Migration
preserves the parent-relative paths already in use under `basePath`.

Relative path templates match from the directory of the catalog that declares
them. Typed captures, URI and absolute templates, discovery captures, and
selected writes to the physical descriptor remain supported.
[Descriptor paths and templates](descriptors.md).

## 0.3.0

### Breaking catalog contract

- Catalogs, resources, locations, descriptor links, and discovery observations reject unknown fields. Put custom properties in the optional `meta` object. It accepts nested JSON and is preserved on save. Use `path` for the catalog directory.
- Sources and targets are maps keyed by registered identifiers. Update CLI selectors, JSON consumers, and Python callers to use keys. For example, use `$.resources.guide.targets.mirrored_guide_on_spo` in the CLI or `catalog.resources["guide"].targets["mirrored_guide_on_spo"]` in Python. Selected resolution reports `effectiveTargets` as a map.
- Source URLs now use `uri`. Use `path` for a scoped or local path and `serviceId` for a provider ID. With multiple locators, `locateBy` selects the authoritative one. Migration preserves the effective address of 0.2.6 sources.
- Omitted or null targets inherit the nearest catalog's targets. An empty target map opts out. An explicit child map replaces inherited targets. Pull still requires one source for each selected artifact it retrieves.

Preview conversion with `fileroute migrate OLD_DESCRIPTOR NEW_DIRECTORY --dry-run`.
Review any metadata conflicts and give ambiguous locations distinct `name`
fields, then rerun without `--dry-run` to write the converted graph. The output
uses a new directory. Point editor integrations at the schema that matches the
installed Fileroute version. [Migration guide](descriptors.md#migrate-the-old-format).


### Publication

Push prepares every payload before uploading. Each receipt records the SHA-256 of
the staged bytes. Use `--run-dir` to retain the prepared files and receipts. A
lost upload response leaves that entry’s outcome unknown and preserves earlier
completed receipts. S3 accepts explicit object targets and preserves literal key
characters such as `%20`.
